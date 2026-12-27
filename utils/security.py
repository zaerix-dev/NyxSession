import time
from collections import defaultdict, deque
from typing import Deque, Dict, Set


class RateLimiter:
    """Per-user sliding-window rate limiter to prevent spam and brute-force abuse."""

    def __init__(self, max_calls: int = 20, window_sec: float = 10.0):
        self.max_calls = max_calls
        self.window_sec = window_sec
        self._hits: Dict[int, Deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        dq = self._hits[user_id]
        cutoff = now - self.window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= self.max_calls:
            return False
        dq.append(now)
        return True


def parse_allowed_users(raw: str) -> Set[int]:
    """Parse comma/space separated Telegram user IDs into an integer set."""
    out: Set[int] = set()
    for tok in (raw or "").replace(";", ",").replace(" ", ",").split(","):
        tok = tok.strip()
        if tok.isdigit():
            out.add(int(tok))
    return out


def is_user_authorized(user_id: int, allowed_users: Set[int], owner_id: int = 0) -> bool:
    """
    If ALLOWED_USERS is empty, bot runs in public isolated-vault mode (every user
    strictly sees only their own user_id workspace).
    If ALLOWED_USERS is non-empty, only listed IDs and OWNER_ID may use the bot.
    """
    if not allowed_users:
        return True
    return user_id in allowed_users or (owner_id > 0 and user_id == owner_id)
