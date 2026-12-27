import os
import random
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Bot Credentials (loaded from .env — never hardcode BOT_TOKEN in public repos)
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
# Optional comma-separated user IDs for Private Mode (leave empty for public isolated vaults)
ALLOWED_USERS = os.getenv("ALLOWED_USERS", "").strip()

# Default Telegram API Credentials (Swiftgram iOS)
API_ID = int(os.getenv("API_ID", "39190103"))
API_HASH = os.getenv("API_HASH", "6a1cac1d5b21da8e543f265cf4c3bc34").strip()

# Realistic Pool of iPhone Models + Matching iOS Versions + Official Swiftgram iOS Versions
# Format: (device_model, system_version, app_version)
IPHONE_PROFILES = [
    ("iPhone 17 Pro", "26.2", "13.5"),
    ("iPhone 17", "26.1", "13.2"),
    ("iPhone 16 Pro", "26.0.1", "13.1.2"),
    ("iPhone 16 Plus", "26.0.1", "13.1.2"),
    ("iPhone 16", "18.6.2", "12.9.3"),
    ("iPhone 15 Pro", "18.7.2", "13.1.2"),
    ("iPhone 15 Plus", "18.7.2", "13.0"),
    ("iPhone 15", "18.5", "12.8"),
    ("iPhone 14 Pro", "18.5", "12.9.3"),
    ("iPhone 14 Plus", "18.4.1", "12.8"),
    ("iPhone 14", "18.4.1", "12.7"),
]

# Default fallback fingerprint
DEVICE_MODEL = os.getenv("DEVICE_MODEL", "iPhone 17 Pro").strip()
SYSTEM_VERSION = os.getenv("SYSTEM_VERSION", "26.2").strip()
APP_VERSION = os.getenv("APP_VERSION", "13.5").strip()
LANG_CODE = os.getenv("LANG_CODE", "en").strip()
SYSTEM_LANG_CODE = os.getenv("SYSTEM_LANG_CODE", "en-US").strip()
RANDOM_IPHONE = os.getenv("RANDOM_IPHONE", "true").strip().lower() not in ("0", "false", "no")

# Optional Proxy URL (e.g., socks5://user:pass@host:port or socks5://127.0.0.1:1080)
# Telegram detects location strictly from the outgoing IP address.
PROXY_URL = os.getenv("PROXY_URL", "").strip()


def pick_iphone_profile():
    """Return a (device_model, system_version, app_version) tuple."""
    if RANDOM_IPHONE and IPHONE_PROFILES:
        return random.choice(IPHONE_PROFILES)
    return (DEVICE_MODEL, SYSTEM_VERSION, APP_VERSION)


def parse_telethon_proxy():
    """Convert PROXY_URL into a Telethon-compatible proxy dict, or None."""
    if not PROXY_URL:
        return None
    u = urlparse(PROXY_URL)
    scheme = (u.scheme or "").lower()
    if scheme in ("socks5", "socks5h"):
        ptype = "socks5"
    elif scheme in ("socks4", "socks4a"):
        ptype = "socks4"
    elif scheme in ("http", "https"):
        ptype = "http"
    else:
        return None
    if not u.hostname or not u.port:
        return None
    proxy = {
        "proxy_type": ptype,
        "addr": u.hostname,
        "port": u.port,
        "rdns": True,
    }
    if u.username:
        proxy["username"] = u.username
    if u.password:
        proxy["password"] = u.password
    return proxy


# Branding & Optional Links
BOT_NAME = os.getenv("BOT_NAME", "˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼").strip()
BOT_SLUG = os.getenv("BOT_SLUG", "nyxsession").strip()
BOT_VERSION = os.getenv("BOT_VERSION", "v3.0").strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/NyxSessionNews").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/NyxSessionChat").strip()
LOG_GROUP_ID = int(os.getenv("LOG_GROUP_ID", "0") or 0)

# Runtime Limits
MAX_CONCURRENT_CHECKS = int(os.getenv("MAX_CONCURRENT_CHECKS", "6"))
CONNECT_TIMEOUT = int(os.getenv("CONNECT_TIMEOUT", "18"))
ACTION_TIMEOUT = int(os.getenv("ACTION_TIMEOUT", "30"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
SESSIONS_PER_PAGE = int(os.getenv("SESSIONS_PER_PAGE", "6"))

# Telegram Production DC Map
DC_MAP = {
    1: ("149.154.175.53", 443, "Miami, US (DC1)"),
    2: ("149.154.167.51", 443, "Amsterdam, NL (DC2)"),
    3: ("149.154.175.100", 443, "Miami, US (DC3)"),
    4: ("149.154.167.91", 443, "Amsterdam, NL (DC4)"),
    5: ("91.108.56.130", 443, "Singapore, SG (DC5)"),
}
