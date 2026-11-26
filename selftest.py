"""Офлайн-самотест: без сетевых запросов и без использования ключей."""
from __future__ import annotations

import tempfile
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from config import Config, _vk_ids
from dialog import BOOKING_RE, MONTHS_RU, DialogManager, load_system_prompt
from excel_store import ExcelStore
from knowledge import KnowledgeBase
from scheduling import Slot, SlotManager, load_masters, parse_target_date
from security import find_prices, find_times, normalize_phone, safe_cell
from vk_longpoll import TypingIndicator, VKLongPoll

ROOT = Path(__file__).resolve().parent


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  OK: {message}")


def main() -> None:
    print("=== Офлайн-проверка чат-бота Lumi ===")
    config = Config.load()
    check(config.gigachat_model == "GigaChat-2", "модель нормализована в доступную GigaChat-2")
    check(not config.issues(), "все обязательные поля .env заполнены")
    check(
        bool(config.vk_admin_ids) and all(value > 0 for value in config.vk_admin_ids),
        "ID администратора для уведомлений задан",
    )
    check(
        config.typing_min_sec >= 2.0 and config.typing_enabled,
        "эффект «печатает» включён и держится минимум 2 c",
    )
    check(
        _vk_ids("VK_ADMIN_IDS", "376090558, 2000000001") == (376090558,),
        "в получатели уведомлений не попадают беседы VK",
    )
    check(safe_cell("=1+1") == "'=1+1", "Excel formula injection нейтрализован")
    check(safe_cell("+79991234567").startswith("'"), "телефон защищён от формул Excel")
    check(normalize_phone("8 (999) 123-45-67") == "+79991234567", "нормализация телефона")
    check(find_times("приходите в 11:30 и 15:00") == {"11:30", "15:00"}, "поиск времени в ответе")
    check(find_prices("это 6 447 ₽") == {"6447"}, "поиск цены в ответе")

    notification = VKLongPoll._booking_notification({
        "booking_id": "LUM-TEST",
        "type": "новая",
        "client": "Анна",
        "phone": "+79991234567",
        "service": "Маникюр 11 (Ногти)",
        "when": "26 ноября (четверг), 15:00",
        "master": "Марина",
        "duration": "77 мин",
        "price": "6956 ₽",
        "wishes": "без дизайна",
        "client_link": "https://vk.com/id376090558",
    })
    check(
        "Новая запись" in notification and "LUM-TEST" in notification
        and "+79991234567" in notification and "15:00" in notification,
        "уведомление администратора содержит детали записи",
    )

    class CountingVK(VKLongPoll):
        def __init__(self, cfg: Config) -> None:
            super().__init__(cfg)
            self.sent: list[str] = []
            self.done = threading.Event()

        def _send_booking_notification(self, text: str) -> None:
            self.sent.append(text)
            self.done.set()

    counting = CountingVK(replace(config, vk_admin_chat_enabled=False))
    check(
        counting._is_admin_chat(376090558) and not counting._is_admin_chat(555),
        "администратор не получает ответы бота как клиент",
    )
    admin_as_client = CountingVK(replace(config, vk_admin_chat_enabled=True))
    check(
        not admin_as_client._is_admin_chat(376090558),
        "режим теста от лица администратора включается отдельно",
    )
    booking_info = {
        "booking_id": "LUM-TEST",
        "type": "новая",
        "client": "Анна",
        "phone": "+79991234567",
        "service": "Маникюр 11 (Ногти)",
        "when": "26 ноября (четверг), 15:00",
        "master": "Марина",
        "duration": "77 мин",
        "price": "6956 ₽",
        "wishes": "-",
        "client_link": "",
    }
    counting.notify_booking(booking_info)
    check(counting.done.wait(2), "уведомление администратора отправлено")
    counting.notify_booking(booking_info)
    check(len(counting.sent) == 1, "одна запись даёт только одно уведомление")

    kb = KnowledgeBase(config.kb_path)
    check(len(kb.services) == 100, "загружено 100 услуг из базы знаний")
    check(len(kb.faq) >= 20, "загружен FAQ")
    check(kb.detect_categories("хочу маникюр") == ["Ногти"], "определение категории Ногти")

    masters = load_masters(config.masters_path)
    check(len(masters) >= 1, "справочник мастеров загружен")
    prompt = config.prompt_path.read_text(encoding="utf-8")
    check("Ирина" in prompt and "Lumi Beauty Studio" in prompt, "системный промпт подключён")
    loaded_prompt = load_system_prompt(config.prompt_path)
    check(
        "Скопируйте" not in loaded_prompt and loaded_prompt.startswith("РОЛЬ И ИДЕНТИЧНОСТЬ"),
        "в систему попадает только сам промпт без служебной шапки",
    )

    with tempfile.TemporaryDirectory() as tmp:
        excel_path = Path(tmp) / "bookings.xlsx"
        store = ExcelStore(excel_path, config.timezone)
        store.sync_masters(masters)
        check(len(store.read_rows("Записи")) == 0, "Excel создан с пустой таблицей записей")

        scheduler = SlotManager(config, masters, store)
        service = next(s for s in kb.services if s.category == "Ногти")
        tomorrow = datetime.now(ZoneInfo(config.timezone)).date() + timedelta(days=1)
        check(parse_target_date("завтра", config) == tomorrow, "парсер даты 'завтра'")
        today = datetime.now(ZoneInfo(config.timezone)).date()
        saturday = today + timedelta(days=(5 - today.weekday()) % 7)
        check(parse_target_date("давайте в субботу", config) == saturday, "парсер даты 'в субботу'")
        check(
            parse_target_date("маникюр на послезавтра", config) == today + timedelta(days=2),
            "парсер даты 'послезавтра'",
        )
        check(
            parse_target_date("давай на следующей неделе", config) == today + timedelta(days=7 - today.weekday()),
            "парсер даты 'на следующей неделе'",
        )
        slots = scheduler.available(service, tomorrow)
        check(bool(slots), "найдены свободные слоты у подходящих мастеров")
        first = slots[0]

        parsed_time = DialogManager._parse_time_preference("Нет, мне удобно после обеда в 15:00")
        check(
            parsed_time == ("15:00", (12 * 60, 24 * 60), "после обеда около 15:00"),
            "распознаётся время суток и точное время",
        )
        afternoon = scheduler.available(
            service, tomorrow, preferred_time="15:00", time_window=(12 * 60, 24 * 60)
        )
        check(
            bool(afternoon) and all(slot.start_min >= 12 * 60 for slot in afternoon),
            "после обеда не предлагаются утренние слоты",
        )
        check(afternoon[0].time >= "15:00", "слоты около 15:00 идут первыми")
        evening = scheduler.available(service, tomorrow, time_window=(17 * 60, 24 * 60))
        check(
            bool(evening) and all(slot.start_min >= 17 * 60 for slot in evening),
            "вечерние слоты начинаются после 17:00",
        )

        check(
            scheduler.is_free(service, first.date, first.time, first.master_id),
            "слот свободен до подтверждения",
        )
        booking_id = store.commit_booking(
            service=service,
            slot=first,
            name="Тест Клиент",
            phone="+79991234567",
            wishes="без дизайна",
            reminder=True,
            peer_hash="testhash",
        )
        check(booking_id.startswith("LUM-"), "запись сохранена в Excel с номером")
        duplicate = store.commit_booking(
            service=service,
            slot=first,
            name="Тест Клиент",
            phone="+79991234567",
            wishes="",
            reminder=True,
            peer_hash="testhash",
        )
        check(
            duplicate == booking_id and len(store.read_rows("Записи")) == 1,
            "повторное подтверждение не создаёт дубль записи",
        )
        check(
            not scheduler.is_free(service, first.date, first.time, first.master_id),
            "занятый слот больше не предлагается",
        )
        history = store.get_client_history("+79991234567")
        check(history["found"] and history["visits"] == 1, "история клиента читается из Excel")

        cancelled = store.mark_cancelled(booking_id, "testhash")
        check(cancelled, "отмена записи отражается в таблице")
        check(
            scheduler.is_free(service, first.date, first.time, first.master_id),
            "после отмены слот снова свободен",
        )

        removed = store.anonymize_client("+79991234567", "testhash")
        check(removed, "запрос на удаление данных обезличивает записи")

    class FakeAI:
        def __init__(self, reply: str) -> None:
            self.reply = reply

        def chat(self, messages: list[dict]) -> str:
            return self.reply

    with tempfile.TemporaryDirectory() as tmp2:
        excel2 = Path(tmp2) / "bookings.xlsx"
        store2 = ExcelStore(excel2, config.timezone)
        store2.sync_masters(masters)
        scheduler2 = SlotManager(config, masters, store2)
        manicure = next(s for s in kb.services if s.name.lower().startswith("маникюр"))
        tomorrow2 = datetime.now(ZoneInfo(config.timezone)).date() + timedelta(days=1)
        picked = scheduler2.available(manicure, tomorrow2)[0]
        token = (
            f"<<<BOOKING service_id={manicure.service_id} date={picked.date} time={picked.time} "
            f"master_id={picked.master_id} name=Анна phone=+79991234567 wishes=->>>"
        )
        notified: list[dict[str, str]] = []
        manager = DialogManager(
            replace(config, excel_path=excel2),
            kb,
            store2,
            scheduler2,
            FakeAI("Зафиксировала удобное время. " + token),
            booking_notifier=notified.append,
        )
        manager.handle(
            777,
            f"Хочу {manicure.name} на завтра. Меня зовут Анна, телефон +7 999 123-45-67.",
        )
        answer = manager.handle(777, "Да, записывай.")
        check("Готово" in answer and "LUM-" in answer, "диалог подтвердил запись через служебный токен")
        check(
            len(notified) == 1 and notified[0]["booking_id"] in answer
            and notified[0]["client_link"] == "https://vk.com/id777",
            "администратор уведомлён о новой записи",
        )
        rows = store2.read_rows("Записи")
        check(len(rows) == 1 and rows[0]["имя"] == "Анна", "запись из диалога попала в Excel")

    class HallucinatingAI:
        """Имитирует модель, которая по привычке называет утренний слот."""

        def chat(self, messages: list[dict]) -> str:
            return "Смотрю, 10:00 свободно — зафиксировать?"

    with tempfile.TemporaryDirectory() as tmp3:
        excel3 = Path(tmp3) / "bookings.xlsx"
        store3 = ExcelStore(excel3, config.timezone)
        store3.sync_masters(masters)
        manager3 = DialogManager(
            replace(config, excel_path=excel3),
            kb,
            store3,
            SlotManager(config, masters, store3),
            HallucinatingAI(),
        )
        manager3.handle(888, f"Здравствуйте! Хочу {manicure.name} на завтра.")
        answer3 = manager3.handle(888, "Нет, мне удобно после обеда в 15:00")
        check("после обеда около 15:00" in answer3, "fallback учитывает пожелание по времени")
        check("15:00 —" in answer3 and "10:00 —" not in answer3, "в ответе только слоты после обеда")
        check(not answer3.startswith("Ирина:"), "ответ без служебного префикса «Ирина: »")

    class PlainAI:
        def chat(self, messages: list[dict]) -> str:
            return "Подскажу: есть несколько вариантов. Какой ближе?"

    with tempfile.TemporaryDirectory() as tmp4:
        excel4 = Path(tmp4) / "bookings.xlsx"
        store4 = ExcelStore(excel4, config.timezone)
        store4.sync_masters(masters)
        manager4 = DialogManager(
            replace(config, excel_path=excel4),
            kb,
            store4,
            SlotManager(config, masters, store4),
            PlainAI(),
        )
        manager4.handle(999, "Здравствуйте! Хочу ногти.")
        session4 = manager4.sessions[999]
        check(
            session4.category == "Ногти" and session4.service_id == "",
            "категория не назначает конкретную услугу за клиента",
        )
        check(bool(session4.catalog), "для категории показан каталог услуг")
        if len(session4.catalog) >= 2:
            second_id = session4.catalog[1]
            manager4.handle(999, "давайте второй")
            check(session4.service_id == second_id, "выбор «второй» привязан к показанному каталогу")

    class BadAI:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, messages: list[dict]) -> str:
            self.calls += 1
            return "Анна, завтра нет свободных слотов. Что хочется сделать — ногти или волосы?"

    with tempfile.TemporaryDirectory() as tmp5:
        excel5 = Path(tmp5) / "bookings.xlsx"
        store5 = ExcelStore(excel5, config.timezone)
        store5.sync_masters(masters)
        bad_ai = BadAI()
        manager5 = DialogManager(
            replace(config, excel_path=excel5),
            kb,
            store5,
            SlotManager(config, masters, store5),
            bad_ai,
        )
        first = manager5.handle(
            555,
            "Хочу маникюр на завтра. Меня зовут Анна. Телефон +7 999 123 45 67",
        )
        second = manager5.handle(555, "давай на следующей неделе")
        third = manager5.handle(555, "маникюр на послезавтра")
        check(
            "Анна" in first and "Маникюр" in first and "•" in first
            and "нет свободных слотов" not in first.lower(),
            "после категории бот сразу показывает каталог услуг",
        )
        check(
            "на следующей неделе" in second and "•" in second,
            "фраза «на следующей неделе» сохраняет категорию и дату",
        )
        check(
            "на послезавтра" in third and "•" in third,
            "«послезавтра» не вызывает повторный вопрос про категорию",
        )
        check(bad_ai.calls == 0, "каталог не зависит от модели")

    class BadDateAI:
        def __init__(self, bad_reply: str) -> None:
            self.bad_reply = bad_reply

        def chat(self, messages: list[dict]) -> str:
            return self.bad_reply

    with tempfile.TemporaryDirectory() as tmp6:
        excel6 = Path(tmp6) / "bookings.xlsx"
        store6 = ExcelStore(excel6, config.timezone)
        store6.sync_masters(masters)
        today = datetime.now(ZoneInfo(config.timezone)).date()
        day_after_tomorrow = today + timedelta(days=2)
        wrong_day = today - timedelta(days=2)
        bad_reply = (
            f"Смотрю, свободно:\n• Суббота, {wrong_day.day} {MONTHS_RU[wrong_day.month]}, 10:00 — Алина, "
            "Дизайн 3, 67 мин, 11919 ₽\n\nПервый удобнее — зафиксировать его?"
        )
        manager6 = DialogManager(
            replace(config, excel_path=excel6),
            kb,
            store6,
            SlotManager(config, masters, store6),
            BadDateAI(bad_reply),
        )
        manager6.handle(
            556,
            "Привет! Меня зовут Ирина. Запишите на ногти на послезавтра, "
            "мой телефон : +7 999 123 45 67",
        )
        slots_answer = manager6.handle(556, "третий")
        wanted = f"{day_after_tomorrow.day} {MONTHS_RU[day_after_tomorrow.month]}"
        wrong = f"{wrong_day.day} {MONTHS_RU[wrong_day.month]}"
        check(
            wanted in slots_answer and wrong not in slots_answer,
            "модельная дата «25 ноября» заменяется реальной датой послезавтра",
        )
        check(
            all(slot.date == day_after_tomorrow.isoformat() for slot in manager6.sessions[556].slots),
            "слоты после выбора «третий» остаются на послезавтра",
        )

    class SlotAI:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, messages: list[dict]) -> str:
            self.calls += 1
            # На «2» модель отвечает нейтрально, на «да» её вызывать не должны.
            return "Хорошо, смотрю."

    with tempfile.TemporaryDirectory() as tmp7:
        excel7 = Path(tmp7) / "bookings.xlsx"
        store7 = ExcelStore(excel7, config.timezone)
        store7.sync_masters(masters)
        slot_ai = SlotAI()
        manager7 = DialogManager(
            replace(config, excel_path=excel7),
            kb,
            store7,
            SlotManager(config, masters, store7),
            slot_ai,
        )
        manager7.handle(
            557,
            "Привет! Меня зовут Ксюша, мой телефон +7 999 456 7892. "
            "Запишите на ногти на послезавтра",
        )
        manager7.handle(557, "2")
        final = manager7.handle(557, "да")
        rows7 = store7.read_rows("Записи")
        check("Готово, Ксюша" in final and "Укрепление 2" in final, "«да» после слотов подтверждает запись")
        check(
            len(rows7) == 1 and "Укрепление 2" in str(rows7[0].get("услуга", "")),
            "выбранная услуга попадает в Excel без служебного токена модели",
        )
        check(slot_ai.calls == 1, "подтверждение «да» не зависит от GigaChat")

    class FakeVK:
        def __init__(self) -> None:
            self.calls = 0

        def set_activity(self, peer_id: int) -> bool:
            self.calls += 1
            return True

    fake_vk = FakeVK()
    typing_config = replace(config, typing_min_sec=0.08, typing_refresh_sec=0.03)
    indicator = TypingIndicator(fake_vk, 12345, typing_config)
    indicator.start()
    indicator.stop()
    check(fake_vk.calls >= 1, "индикатор «печатает» включается")
    calls_after_stop = fake_vk.calls
    indicator.stop()
    check(fake_vk.calls == calls_after_stop, "повторный stop не вызывает лишних запросов")

    disabled_vk = FakeVK()
    disabled = TypingIndicator(disabled_vk, 12345, replace(config, typing_enabled=False))
    disabled.start()
    disabled.stop()
    check(disabled_vk.calls == 0, "индикатор можно отключить через TYPING_INDICATOR_ENABLED")

    sample_reply = (
        "Готово! "
        "<<<BOOKING service_id=row1 date=2026-11-25 time=11:30 master_id=m1 "
        "name=Анна phone=+79991234567 wishes=->>>"
    )
    match = BOOKING_RE.search(sample_reply)
    check(match is not None, "служебный токен бронирования распознаётся")
    if match:
        check(match.group(3) == "11:30" and match.group(6) == "+79991234567", "поля токена читаются")

    print("=== Все проверки пройдены ===")


if __name__ == "__main__":
    main()
