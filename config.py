"""Загрузка и валидация конфигурации из .env.

Секреты никогда не логируются: наружу отдаются только длины значений
и список названий отсутствующих переменных.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"

MODEL_ALIASES = {
    "GigaChat 2 Lite": "GigaChat-2",
    "GigaChat-2-Lite": "GigaChat-2",
    "GigaChat 2": "GigaChat-2",
    "GigaChat-2": "GigaChat-2",
    "GigaChat 2 Pro": "GigaChat-2-Pro",
    "GigaChat-2-Pro": "GigaChat-2-Pro",
    "GigaChat Pro": "GigaChat-Pro",
    "GigaChat-Pro": "GigaChat-Pro",
    "GigaChat": "GigaChat",
}


class ConfigError(RuntimeError):
    """Критическая ошибка конфигурации."""


def _raw(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int, minimum: int = 1) -> int:
    value = _raw(name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} должен быть целым числом") from exc
    if parsed < minimum:
        raise ConfigError(f"{name} должен быть >= {minimum}")
    return parsed


def _float(name: str, default: float, minimum: float = 0.0) -> float:
    value = _raw(name).replace(",", ".")
    if not value:
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} должен быть числом") from exc
    if parsed < minimum:
        raise ConfigError(f"{name} должен быть >= {minimum}")
    return parsed


def _vk_ids(name: str, default: str = "") -> tuple[int, ...]:
    """'376090558, https://vk.com/id123' -> (376090558, 123)."""
    result: list[int] = []
    for part in _raw(name, default).replace(";", ",").split(","):
        token = part.strip().rstrip("/")
        if not token:
            continue
        token = token.rsplit("/", 1)[-1]
        match = re.fullmatch(r"(?:id)?(\d+)", token, re.IGNORECASE)
        if match:
            value = int(match.group(1))
            # Числа >= 2_000_000_000 — это беседы/сообщества, а не личные ID.
            if 0 < value < 2_000_000_000 and value not in result:
                result.append(value)
    return tuple(result)


def _bool(name: str, default: bool = True) -> bool:
    value = _raw(name).lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} ожидает true/false")


def parse_hours(raw: str) -> tuple[int, int]:
    """'10:00-21:00' -> (600, 1260)."""
    try:
        left, right = raw.split("-", 1)
        h1, m1 = (int(x) for x in left.strip().split(":"))
        h2, m2 = (int(x) for x in right.strip().split(":"))
    except (ValueError, AttributeError) as exc:
        raise ConfigError("SALON_WORK_HOURS должен быть формата HH:MM-HH:MM") from exc
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if not (0 <= start < end <= 24 * 60):
        raise ConfigError("Некорректный диапазон SALON_WORK_HOURS")
    return start, end


@dataclass(frozen=True)
class Config:
    gigachat_auth_key: str
    gigachat_client_id: str
    gigachat_client_secret: str
    gigachat_scope: str
    gigachat_model: str
    gigachat_api_base: str
    gigachat_oauth_url: str
    gigachat_verify_ssl: bool
    gigachat_ca_bundle: Path | None
    gigachat_timeout: int
    gigachat_oauth_timeout: int

    vk_access_token: str
    vk_group_id: str
    vk_api_version: str
    vk_longpoll_wait: int
    vk_api_base: str
    typing_enabled: bool
    typing_min_sec: float
    typing_refresh_sec: int
    booking_notify_enabled: bool
    vk_admin_ids: tuple[int, ...]
    vk_admin_chat_enabled: bool

    kb_path: Path
    prompt_path: Path
    masters_path: Path
    excel_path: Path
    log_path: Path

    timezone: str
    work_start: int
    work_end: int
    slot_step: int
    booking_buffer: int
    max_slots: int

    max_history: int
    session_ttl_hours: int
    rate_limit: int
    max_message_chars: int
    log_level: str

    @classmethod
    def load(cls) -> "Config":
        load_dotenv(ENV_PATH, override=False)
        model_raw = _raw("GIGACHAT_MODEL", "GigaChat-2-Lite")
        model = MODEL_ALIASES.get(model_raw, model_raw)
        hours = parse_hours(_raw("SALON_WORK_HOURS", "10:00-21:00"))
        return cls(
            gigachat_auth_key=_raw("GIGACHAT_AUTHORIZATION_KEY"),
            gigachat_client_id=_raw("GIGACHAT_CLIENT_ID"),
            gigachat_client_secret=_raw("GIGACHAT_CLIENT_SECRET"),
            gigachat_scope=_raw("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            gigachat_model=model,
            gigachat_api_base=_raw("GIGACHAT_API_BASE", "https://api.giga.chat/v1").rstrip("/"),
            gigachat_oauth_url=_raw(
                "GIGACHAT_OAUTH_URL",
                "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
            ),
            gigachat_verify_ssl=_bool("GIGACHAT_VERIFY_SSL", True),
            gigachat_ca_bundle=(
                (ROOT / _raw("GIGACHAT_CA_BUNDLE")).resolve()
                if _raw("GIGACHAT_CA_BUNDLE")
                else None
            ),
            gigachat_timeout=_int("GIGACHAT_TIMEOUT", 30),
            gigachat_oauth_timeout=_int("GIGACHAT_OAUTH_TIMEOUT", 15),
            vk_access_token=_raw("VK_ACCESS_TOKEN"),
            vk_group_id=_raw("VK_GROUP_ID"),
            vk_api_version=_raw("VK_API_VERSION", "5.199"),
            vk_longpoll_wait=_int("VK_LONGPOLL_WAIT", 25),
            vk_api_base=_raw("VK_API_BASE", "https://api.vk.com/method").rstrip("/"),
            typing_enabled=_bool("TYPING_INDICATOR_ENABLED", True),
            typing_min_sec=_float("TYPING_MIN_SEC", 2.0),
            typing_refresh_sec=_int("TYPING_REFRESH_SEC", 3),
            booking_notify_enabled=_bool("BOOKING_NOTIFY_ENABLED", True),
            vk_admin_ids=_vk_ids("VK_ADMIN_IDS"),
            vk_admin_chat_enabled=_bool("VK_ADMIN_CHAT_ENABLED", False),
            kb_path=ROOT / _raw("KB_PATH", "База_знании_салона_Lumi.xlsx"),
            prompt_path=ROOT / _raw("SYSTEM_PROMPT_PATH", "system_prompt_irina.md"),
            masters_path=ROOT / _raw("MASTERS_PATH", "data/masters.json"),
            excel_path=ROOT / _raw("EXCEL_PATH", "data/bookings.xlsx"),
            log_path=ROOT / _raw("LOG_PATH", "data/bot.log"),
            timezone=_raw("BOT_TIMEZONE", "Europe/Moscow"),
            work_start=hours[0],
            work_end=hours[1],
            slot_step=_int("SLOT_STEP_MIN", 30),
            booking_buffer=_int("BOOKING_BUFFER_MIN", 10, minimum=0),
            max_slots=_int("MAX_SLOTS_TO_OFFER", 3),
            max_history=_int("MAX_HISTORY_TURNS", 12),
            session_ttl_hours=_int("SESSION_TTL_HOURS", 24),
            rate_limit=_int("RATE_LIMIT_PER_MIN", 12),
            max_message_chars=_int("MAX_USER_MESSAGE_CHARS", 2000),
            log_level=_raw("LOG_LEVEL", "INFO").upper(),
        )

    def issues(self) -> list[str]:
        """Список проблем конфигурации без утечки секретов."""
        problems: list[str] = []
        if not self.gigachat_auth_key and not (
            self.gigachat_client_id and self.gigachat_client_secret
        ):
            problems.append(
                "GIGACHAT_AUTHORIZATION_KEY или пара GIGACHAT_CLIENT_ID+GIGACHAT_CLIENT_SECRET"
            )
        if not self.vk_access_token:
            problems.append("VK_ACCESS_TOKEN")
        if not self.vk_group_id or not self.vk_group_id.lstrip("-").isdigit():
            problems.append("VK_GROUP_ID (только цифры)")
        if not self.kb_path.exists():
            problems.append(f"KB_PATH: {self.kb_path.name}")
        if not self.prompt_path.exists():
            problems.append(f"SYSTEM_PROMPT_PATH: {self.prompt_path.name}")
        if not self.masters_path.exists():
            problems.append(f"MASTERS_PATH: {self.masters_path.relative_to(ROOT)}")
        if not self.gigachat_verify_ssl:
            problems.append("ВНИМАНИЕ: GIGACHAT_VERIFY_SSL=false (TLS не проверяется)")
        if self.gigachat_ca_bundle and not self.gigachat_ca_bundle.exists():
            problems.append(f"GIGACHAT_CA_BUNDLE: {self.gigachat_ca_bundle.name}")
        return problems

    def safe_summary(self) -> dict[str, str | bool]:
        """Безопасная сводка для --check."""
        return {
            "GigaChat auth": "Authorization Key" if self.gigachat_auth_key else "Client ID/Secret",
            "GigaChat model": self.gigachat_model,
            "GigaChat scopes": self.gigachat_scope,
            "TLS verify": self.gigachat_verify_ssl,
            "CA bundle": self.gigachat_ca_bundle.name if self.gigachat_ca_bundle else "system",
            "VK group": self.vk_group_id,
            "VK API": self.vk_api_version,
            "Typing": f"вкл, {self.typing_min_sec:.1f} c" if self.typing_enabled else "выкл",
            "Booking notify": (
                f"вкл, {len(self.vk_admin_ids)} получатель(ей)" if self.booking_notify_enabled else "выкл"
            ),
            "Admin chat": "как клиент" if self.vk_admin_chat_enabled else "только заявки",
            "Work hours": f"{self.work_start // 60:02d}:{self.work_start % 60:02d}"
            f"-{self.work_end // 60:02d}:{self.work_end % 60:02d}",
        }
