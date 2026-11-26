"""Точка входа чат-бота Lumi Beauty Studio.

Запуск:
    python bot.py --check     # офлайн-проверка конфигурации, базы и Excel
    python bot.py             # запуск Long Poll
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config import Config, ConfigError
from dialog import DialogManager
from excel_store import ExcelStore
from gigachat import GigaChatClient
from knowledge import KnowledgeBase
from scheduling import SlotManager, load_masters
from security import PIIFilter, hash_peer
from vk_longpoll import VKLongPoll

log = logging.getLogger(__name__)


def setup_logging(config: Config) -> None:
    config.log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.FileHandler(config.log_path, encoding="utf-8")
    handler.addFilter(PIIFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    console = logging.StreamHandler(sys.stdout)
    console.addFilter(PIIFilter())
    console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO), handlers=[handler, console])


def build_components(config: Config) -> tuple[DialogManager, VKLongPoll, ExcelStore]:
    kb = KnowledgeBase(config.kb_path)
    masters = load_masters(config.masters_path)
    store = ExcelStore(config.excel_path, config.timezone)
    store.sync_masters(masters)
    scheduler = SlotManager(config, masters, store)
    ai = GigaChatClient(config)
    vk = VKLongPoll(config)
    dialog = DialogManager(config, kb, store, scheduler, ai, booking_notifier=vk.notify_booking)
    return dialog, vk, store


def run_check(config: Config) -> int:
    log.info("Проверка конфигурации (без сетевых запросов)...")
    for key, value in config.safe_summary().items():
        log.info("  %s: %s", key, value)
    issues = config.issues()
    if issues:
        for item in issues:
            log.error("  Не хватает/проблема: %s", item)
        return 1

    kb = KnowledgeBase(config.kb_path)
    log.info("  База знаний: %s услуг, %s FAQ, %s ролей", len(kb.services), len(kb.faq), len(kb.team_roles))
    masters = load_masters(config.masters_path)
    log.info("  Мастеров в справочнике: %s", len(masters))
    store = ExcelStore(config.excel_path, config.timezone)
    store.sync_masters(masters)
    log.info("  Excel готов: %s", config.excel_path.name)

    scheduler = SlotManager(config, masters, store)
    tomorrow = datetime.now(ZoneInfo(config.timezone)).date() + timedelta(days=1)
    sample = next((s for s in kb.services if s.category == "Ногти"), None)
    if sample:
        slots = scheduler.available(sample, tomorrow)
        log.info("  Проверка слотов (%s, %s): найдено %s", sample.name, tomorrow, len(slots))
    log.info("  Хэш тестового peer: %s", hash_peer(1))
    log.info("Проверка завершена успешно.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Чат-бот Lumi Beauty Studio")
    parser.add_argument("--check", action="store_true", help="только офлайн-проверка")
    args = parser.parse_args()

    try:
        config = Config.load()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}")
        return 2

    setup_logging(config)
    if args.check:
        return run_check(config)

    issues = config.issues()
    if issues:
        for item in issues:
            log.error("Конфигурация: %s", item)
        return 1

    dialog, vk, _ = build_components(config)
    log.info("Бот запущен. Группа ВК: %s, модель: %s", config.vk_group_id, config.gigachat_model)

    def shutdown(signum, frame) -> None:
        log.info("Получен сигнал завершения, останавливаем Long Poll")
        vk.stop()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    def handle(peer_id: int, text: str) -> str:
        return dialog.handle(peer_id, text)

    vk.run(handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
