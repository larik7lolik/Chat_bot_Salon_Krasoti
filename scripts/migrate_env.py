"""Безопасная миграция .env к каноничным именам переменных.

Скрипт читает текущие значения (в том числе legacy-ключи с пробелами),
переносит их в каноничные имена и дописывает отсутствующие настройки.
Значения секретов никогда не выводятся в stdout.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"


def parse_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def main() -> None:
    old = parse_env(ENV_PATH)

    auth_key = old.get("GIGACHAT_AUTHORIZATION_KEY") or old.get("Authorization key", "")
    client_id = old.get("GIGACHAT_CLIENT_ID") or old.get("Client ID", "")
    client_secret = old.get("GIGACHAT_CLIENT_SECRET", "")
    scope = old.get("GIGACHAT_SCOPE") or old.get("Scope", "GIGACHAT_API_PERS") or "GIGACHAT_API_PERS"
    model_raw = old.get("GIGACHAT_MODEL") or old.get("model", "GigaChat 2 Lite") or "GigaChat 2 Lite"
    model_map = {
        "GigaChat 2 Lite": "GigaChat-2-Lite",
        "GigaChat-2-Lite": "GigaChat-2-Lite",
        "GigaChat 2": "GigaChat-2",
        "GigaChat-2": "GigaChat-2",
        "GigaChat 2 Pro": "GigaChat-2-Pro",
        "GigaChat-2-Pro": "GigaChat-2-Pro",
        "GigaChat Pro": "GigaChat-Pro",
        "GigaChat-Pro": "GigaChat-Pro",
        "GigaChat": "GigaChat",
    }
    model = model_map.get(model_raw, model_raw.strip())

    vk_token = old.get("VK_ACCESS_TOKEN") or old.get("VK_GROUP_TOKEN", "")
    vk_group = old.get("VK_GROUP_ID", "")
    vk_version = old.get("VK_API_VERSION", "5.199") or "5.199"

    content = f"""# ============================================================
# Lumi Beauty Studio — конфигурация чат-бота
# ВАЖНО: файл содержит секреты, не добавляйте его в git.
# Пустые значения — те, что нужно вставить вручную.
# ============================================================

# --- GigaChat API ---
# Способ 1 (рекомендуемый по документации): Authorization Key из Studio.
GIGACHAT_AUTHORIZATION_KEY={auth_key}

# Способ 2 (резервный): Client ID + Client Secret.
# Если Authorization Key заполнен, Client Secret можно оставить пустым.
GIGACHAT_CLIENT_ID={client_id}
GIGACHAT_CLIENT_SECRET={client_secret}

GIGACHAT_SCOPE={scope}
GIGACHAT_MODEL={model}
GIGACHAT_API_BASE=https://api.giga.chat/v1
GIGACHAT_OAUTH_URL=https://ngw.devices.sberbank.ru:9443/api/v2/oauth
# true = проверять TLS-сертификат. Не отключайте без крайней необходимости.
GIGACHAT_VERIFY_SSL=true
GIGACHAT_TIMEOUT=30
GIGACHAT_OAUTH_TIMEOUT=15

# --- VK API (сообщество) ---
# Токен сообщества с правами messages, groups, manage (Long Poll).
VK_ACCESS_TOKEN={vk_token}
VK_GROUP_ID={vk_group}
VK_API_VERSION={vk_version}
VK_LONGPOLL_WAIT=25
VK_API_BASE=https://api.vk.com/method
TYPING_INDICATOR_ENABLED=true
TYPING_MIN_SEC=2.0
TYPING_REFRESH_SEC=3
BOOKING_NOTIFY_ENABLED=true
VK_ADMIN_IDS=
VK_ADMIN_CHAT_ENABLED=false

# --- Файлы ---
KB_PATH=База_знании_салона_Lumi.xlsx
SYSTEM_PROMPT_PATH=system_prompt_irina.md
MASTERS_PATH=data/masters.json
EXCEL_PATH=data/bookings.xlsx
LOG_PATH=data/bot.log

# --- Расписание и запись ---
# УКАЖИТЕ РЕАЛЬНЫЕ ЧАСЫ САЛОНА. Значение ниже используется ботом как
# настройка администратора, а не как выдумка модели.
BOT_TIMEZONE=Europe/Moscow
SALON_WORK_HOURS=10:00-21:00
SLOT_STEP_MIN=30
BOOKING_BUFFER_MIN=10
MAX_SLOTS_TO_OFFER=3

# --- Безопасность и память диалога ---
MAX_HISTORY_TURNS=12
SESSION_TTL_HOURS=24
RATE_LIMIT_PER_MIN=12
MAX_USER_MESSAGE_CHARS=2000
LOG_LEVEL=INFO

# Legacy-ключи перенесены в каноничные поля выше и здесь недублируются.
# Client ID -> GIGACHAT_CLIENT_ID
# Authorization key -> GIGACHAT_AUTHORIZATION_KEY
# Scope -> GIGACHAT_SCOPE
# model -> GIGACHAT_MODEL
# VK_GROUP_TOKEN -> VK_ACCESS_TOKEN
"""
    ENV_PATH.write_text(content, encoding="utf-8")
    try:
        ENV_PATH.chmod(0o600)
    except OSError:
        pass
    print("OK: .env обновлён без вывода секретов.")


if __name__ == "__main__":
    main()
