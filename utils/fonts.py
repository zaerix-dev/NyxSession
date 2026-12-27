import html
import json
import re
from typing import Any, Dict, Iterable, Tuple

_SMALL_CAPS_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
)

# Preserve Telegram clickable /commands, @usernames, URLs, and HTML/code blocks verbatim
_PROTECTED_TOKEN_RE = re.compile(
    r"(<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>|<[^>]+>|https?://\S+|@[A-Za-z0-9_]+|(?<![A-Za-z0-9_])/[a-zA-Z][a-zA-Z0-9_]*)",
    re.DOTALL | re.IGNORECASE,
)

# Mobile-safe compact monochrome dividers (never wrap on narrow Telegram screens)
DIVIDER = "──────────────"
THIN_LINE = "──────────"


def sc(text: str) -> str:
    """
    Convert ASCII Latin letters to clean Unicode Small Caps while preserving
    Telegram clickable /commands (e.g. /cancel, /done), @usernames, and URLs.
    """
    if not text:
        return ""
    s = str(text)
    parts = _PROTECTED_TOKEN_RE.split(s)
    out = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
        else:
            out.append(part.translate(_SMALL_CAPS_MAP))
    return "".join(out)


def sc_html(text: str) -> str:
    """
    Convert visible prose in an HTML string to Unicode Small Caps while
    preserving HTML tags, <code>/<pre> payloads, /commands, URLs, and @usernames intact.
    """
    return sc(text)


def card_header(title: str, subtitle: str = "", glyph: str = "◈") -> str:
    """Render a sleek, compact monochrome Small Caps header."""
    head = f"{glyph} <b>{sc(title)}</b>"
    if subtitle:
        return f"{head}\n<i>{sc(subtitle)}</i>\n{DIVIDER}"
    return f"{head}\n{DIVIDER}"


def quote(body: str, expandable: bool = False) -> str:
    """Wrap HTML body inside a Telegram native blockquote (optionally expandable)."""
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{body}</{tag.split()[0]}>"


def json_block(payload: Dict[str, Any]) -> str:
    """Render structured key-value metadata as a clean copyable JSON code block."""
    raw = json.dumps(payload, indent=2, ensure_ascii=False)
    return f'<pre><code class="language-json">{html.escape(raw)}</code></pre>'


def kv_tree(rows: Iterable[Tuple[str, str]], indent: str = "") -> str:
    """Render key-value pairs as a crisp Unicode box-branch tree."""
    items = [(k, v) for k, v in rows if k is not None and v is not None]
    if not items:
        return ""
    lines = []
    last_idx = len(items) - 1
    for i, (label, val) in enumerate(items):
        branch = "┗" if i == last_idx else "┣"
        lines.append(f"{indent}{branch} {sc(label)}: {val}")
    return "\n".join(lines)


def progress_bar(done: int, total: int, elapsed: float = 0.0, width: int = 10) -> str:
    """Render a clean monochrome progress bar (e.g. ▰▰▰▰▱▱▱▱▱▱ 1/2 · 0.6s)."""
    total = max(1, int(total))
    done = max(0, min(int(done), total))
    filled = int(round((done / total) * width))
    bar = "▰" * filled + "▱" * (width - filled)
    return f"<code>{bar}</code>  {done}/{total} · {elapsed:.1f}s"


def status_badge(status: str) -> str:
    st = (status or "").lower()
    if st == "active":
        return f"✓ {sc('Active')}"
    if st == "dead":
        return f"✕ {sc('Dead')}"
    return f"• {sc('Other')}"


def format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)
