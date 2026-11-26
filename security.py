"""Утилиты безопасности: санитайзинг, маскировка PII, rate limit."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import defaultdict, deque
from typing import Any

CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PHONE_RE = re.compile(r"(?:\+7|8|7)?[\s()\-]*\d[\d\s()\-]{8,}\d")
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
PRICE_RE = re.compile(r"(?<![\d])(\d[\d\s,]*)\s*(?:₽|руб)", re.IGNORECASE)

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_text(text: str, max_len: int = 2000) -> str:
    """Очищает пользовательский текст от управляющих символов и лишнего шума."""
    cleaned = CONTROL_CHARS.sub("", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"\n{4,}", "\n\n\n", cleaned)
    cleaned = re.sub(r"[ \t]{3,}", "  ", cleaned)
    return cleaned.strip()[:max_len]


def safe_cell(value: Any, max_len: int = 32000) -> Any:
    """Защита Excel от formula injection и слишком длинных значений."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    if text and text[0] in FORMULA_PREFIXES:
        text = "'" + text
    return text[:max_len]


def normalize_phone(raw: str) -> str | None:
    """Приводит телефон к +7XXXXXXXXXX. Возвращает None, если номер не найден."""
    if not raw:
        return None
    matches = PHONE_RE.findall(raw)
    if not matches:
        return None
    candidate = max(matches, key=lambda m: sum(ch.isdigit() for ch in m))
    digits = "".join(ch for ch in candidate if ch.isdigit())
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    if len(digits) > 10 and digits.startswith("7"):
        return "+7" + digits[1:11]
    if len(digits) > 10 and digits.startswith("8"):
        return "+7" + digits[1:11]
    return None


def normalize_time(value: str) -> str | None:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value.strip())
    if not m:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def find_times(text: str) -> set[str]:
    result = set()
    for h, m in TIME_RE.findall(text or ""):
        normalized = normalize_time(f"{h}:{m}")
        if normalized:
            result.add(normalized)
    return result


def find_prices(text: str) -> set[str]:
    return {re.sub(r"[\s,]", "", m) for m in PRICE_RE.findall(text or "")}


def hash_peer(peer_id: int | str, salt: str = "lumi-bot") -> str:
    digest = hashlib.sha256(f"{salt}:{peer_id}".encode("utf-8")).hexdigest()
    return digest[:12]


class PIIFilter(logging.Filter):
    """Вырезает телефоны, e-mail и длинные цифровые последовательности из логов."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        message = PHONE_RE.sub("[PHONE_REDACTED]", message)
        message = EMAIL_RE.sub("[EMAIL_REDACTED]", message)
        message = CARD_RE.sub("[CARD_REDACTED]", message)
        record.msg = message
        record.args = ()
        return True


class RateLimiter:
    """Простой in-memory лимитер на peer_id."""

    def __init__(self, limit: int = 12, window: int = 60) -> None:
        self.limit = limit
        self.window = window
        self._events: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, peer_id: int) -> bool:
        now = time.monotonic()
        bucket = self._events[peer_id]
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(now)
        return True

    def cleanup(self, active_peers: set[int]) -> None:
        for peer in list(self._events):
            if peer not in active_peers:
                self._events.pop(peer, None)
