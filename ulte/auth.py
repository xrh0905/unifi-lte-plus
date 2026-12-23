"""Local password and session management. Derived from uhg/auth.py."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time

ITERATIONS = 600_000
SESSION_TTL_S = 12 * 3600
COOKIE = "__Host-ulte_session"


def hash_password(pw: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return (
        f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"
    )


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


class Sessions:
    """In-memory session tokens (a restart logs everyone out), plus login throttling."""

    def __init__(self, ttl: float = SESSION_TTL_S, clock=time.time):
        self.ttl, self.clock = ttl, clock
        self._s: dict[str, float] = {}
        self._fail: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def create(self) -> str:
        tok = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._s = {k: v for k, v in self._s.items() if v > now}
            self._s[tok] = now + self.ttl
        return tok

    def valid(self, tok: str | None) -> bool:
        if not tok:
            return False
        with self._lock:
            exp = self._s.get(tok)
            return bool(exp and exp > self.clock())

    def drop(self, tok: str | None) -> None:
        with self._lock:
            self._s.pop(tok or "", None)

    def clear(self) -> None:
        with self._lock:
            self._s.clear()

    # 5 failures per client -> locked out for 60 s (doubles per further failure, max 15 min)
    def locked(self, client: str) -> float:
        with self._lock:
            _n, until = self._fail.get(client, (0, 0.0))
            return max(0.0, until - self.clock())

    def failed(self, client: str) -> None:
        with self._lock:
            n, _ = self._fail.get(client, (0, 0.0))
            n += 1
            until = self.clock() + (min(900, 60 * 2 ** min(n - 5, 4)) if n >= 5 else 0)
            self._fail[client] = (n, until)

    def succeeded(self, client: str) -> None:
        with self._lock:
            self._fail.pop(client, None)
