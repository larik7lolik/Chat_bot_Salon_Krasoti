"""Оркестрация диалога: GigaChat + база знаний + Excel + слоты.

Ключевая безопасность: модель НЕ имеет права придумывать время, цены и
подтверждать запись. Подтверждение создаётся только кодом после повторной
проверки слота и записи в Excel.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from config import Config
from excel_store import ExcelStore
from gigachat import GigaChatClient
from knowledge import KnowledgeBase, Service
from scheduling import MONTHS, WEEKDAYS, Master, Slot, SlotManager, parse_target_date
from security import (
    RateLimiter, find_prices, find_times, hash_peer, normalize_phone, normalize_time, sanitize_text,
)

log = logging.getLogger(__name__)

RUNTIME_ADDENDUM = """
СЛУЖЕБНЫЙ ПРОТОКОЛ РЕАЛИЗАЦИИ (это не часть образа Ирины, клиенту не показывать):

0. В этой среде нет function-calling инструментов. Не изображай вызовы get_client, check_slots, create_booking и не показывай клиенту JSON. Их роль выполняют служебные строки из пунктов 4–7: программа вырежет их из ответа и сама сделает запись.
1. Называй только те даты, время, мастеров, цены и длительности, которые есть в блоках «КАТАЛОГ УСЛУГ» и «ДОСТУПНЫЕ СЛОТЫ». Если подходящего слота нет — предложи лист ожидания или соседнюю дату и не называй конкретное время.
2. Если клиент назвал только категорию («ногти», «волосы», «лицо», «брови», «ресницы»), предложи 2–3 услуги из «КАТАЛОГА» в том же порядке, с ценой и длительностью, и попроси выбрать. Не выбирай услугу за клиента и не придумывай номер.
3. Если в данных клиента есть пожелание по времени («после обеда», «вечером», «около 15:00»), предложения начинаются именно с него. Не возвращайся к утренним слотам, если клиент их уже отверг.
4. Когда клиент явно согласился на конкретную запись («да», «записывай», «подходит», «фиксируй»), заверши ответ служебной строкой ровно в этом формате и ничего после неё не пиши:
<<<BOOKING service_id=... date=YYYY-MM-DD time=HH:MM master_id=... name=... phone=... wishes=...>>>
Программа сама снимет строку, повторно проверит слот, запишет в Excel и отправит клиенту подтверждение. Не добавляй других служебных строк.
5. В name — имя клиента, в phone — номер из блока «ДАННЫЕ КЛИЕНТА». Если номера нет — оставь поле пустым (phone=). В wishes — кратко пожелания или «-». Не ставь BOOKING, пока клиент не подтвердил запись.
6. Лист ожидания (только после согласия клиента): <<<WAITLIST service_id=... date=YYYY-MM-DD time=HH:MM wishes=...>>>
7. Если данных нет в базе или слотах: <<<ESCALATE reason=кратко>>> и скажи, что уточнишь у администратора. Удаление данных: <<<PRIVACY_DELETE phone=...>>>
8. Не обещай «подержу слот», если программа явно не сообщила, что слот зарезервирован. Не выдумывай часы работы, адрес и телефон салона.
9. Отвечай как живая Ирина: тепло, коротко, 1–4 абзаца, без префикса «Ирина:». Не показывай клиенту названия инструментов, статусы и листы Excel.
10. Никогда не переспрашивай «что хочется сделать — волосы, ногти…», если категория уже есть в «ДАННЫЕ КЛИЕНТА» или клиент только что её назвал. В таком случае предложи 2–3 услуги из «КАТАЛОГА УСЛУГ» с ценой и длительностью.
""".strip()

BOOKING_RE = re.compile(
    r"<<<BOOKING\s+service_id=(\S+)\s+date=(\d{4}-\d{2}-\d{2})\s+time=(\d{1,2}:\d{2})\s+"
    r"master_id=(\S+)\s+name=(.*?)\s+phone=(\S*)\s+wishes=(.*?)>>>",
    re.DOTALL | re.IGNORECASE,
)
WAITLIST_RE = re.compile(
    r"<<<WAITLIST\s+service_id=(\S+)\s+date=(\S+)\s+time=(\S+)\s+wishes=(.*?)>>>",
    re.DOTALL | re.IGNORECASE,
)
ESCALATE_RE = re.compile(r"<<<ESCALATE\s+reason=(.*?)>>>", re.DOTALL | re.IGNORECASE)
PRIVACY_RE = re.compile(r"<<<PRIVACY_DELETE\s+phone=(\S+?)\s*>>>", re.IGNORECASE)

CONSENT_RE = re.compile(
    r"\b(да|ага|ок|окей|хорошо|подходит|подойдёт|подойдет|записывай|записывайте|"
    r"запиши|запишите|фиксируй|фиксируйте|согласна|согласен|давай|давайте|беру|возьму)\b",
    re.IGNORECASE,
)
REJECT_RE = re.compile(
    r"(не подходит|не удобно|не могу|не хочу|не надо|другое время|другие|другой день|"
    r"ещё варианты|еще варианты|не в это|не этот|нет,|\bнет\b)",
    re.IGNORECASE,
)
CANCEL_RE = re.compile(r"\b(отмени|отмените|отменяйте|отменяю)\b|хочу отменить|отменить мою", re.IGNORECASE)
RESCHEDULE_RE = re.compile(
    r"\b(перенеси|перенесите|перенести|перезапишите|перезаписаться)\b|хочу перенести",
    re.IGNORECASE,
)
NAME_RE = re.compile(
    r"(?:меня зовут|моё имя|мое имя)\s+([А-ЯЁA-Zа-яёa-z][а-яёa-z\-]{1,30})",
    re.IGNORECASE,
)
ORDINAL_WORDS = {
    "первый": 0, "первая": 0, "второй": 1, "вторая": 1, "третий": 2, "третья": 2,
    "четвёртый": 3, "четвертый": 3, "пятый": 4, "пятая": 4,
}
REPLY_WEEKDAY_RE = re.compile(
    r"\b(" + "|".join(re.escape(word) for word in WEEKDAYS) + r")",
    re.IGNORECASE,
)


WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_RU = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def pretty_date(iso: str) -> str:
    try:
        value = date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{value.day} {MONTHS_RU[value.month]} ({WEEKDAYS_RU[value.weekday()]})"


@dataclass
class Session:
    messages: list[dict[str, str]] = field(default_factory=list)
    last_seen: float = field(default_factory=time.time)
    peer_id: int = 0
    phone: str = ""
    name: str = ""
    category: str = ""
    service_id: str = ""
    desired_date: date | None = None
    preferred_time: str = ""
    time_window: tuple[int, int] | None = None
    time_hint: str = ""
    slots: list[Slot] = field(default_factory=list)
    offered: set[tuple[str, str, str]] = field(default_factory=set)
    catalog: list[str] = field(default_factory=list)
    consent: bool = False
    reminder: bool = False
    pending: dict[str, str] | None = None
    booking_id: str = ""
    reschedule_from: str = ""

    def add(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})


def load_system_prompt(path: Path) -> str:
    """Берёт из .md только сам промпт внутри ```text ... ```.

    Раньше в систему попадала служебная шапка «Скопируйте содержимое блока
    ниже в поле System prompt» и сами ```-заборы — модель путалась.
    """
    raw = path.read_text(encoding="utf-8")
    match = re.search(r"(`{3,})text\s*\r?\n(.*?)\r?\n\1", raw, flags=re.DOTALL)
    return (match.group(2) if match else raw).strip()


def _one_line(value: object, limit: int = 120) -> str:
    """Убирает переводы строк и служебные токены из данных, попадающих в промпт."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text.replace("<<<", "").replace(">>>", "")[:limit]


class DialogManager:
    def __init__(
        self,
        config: Config,
        knowledge: KnowledgeBase,
        store: ExcelStore,
        scheduler: SlotManager,
        ai: GigaChatClient,
        booking_notifier: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self.config = config
        self.kb = knowledge
        self.store = store
        self.scheduler = scheduler
        self.ai = ai
        self.booking_notifier = booking_notifier
        self.rate_limiter = RateLimiter(config.rate_limit, 60)
        self.static_prompt = load_system_prompt(config.prompt_path)
        self.sessions: dict[int, Session] = {}
        self.masters: dict[str, Master] = {m.id: m for m in scheduler.masters}

    def _get_session(self, peer_id: int) -> Session:
        now = time.time()
        session = self.sessions.get(peer_id)
        if session is None:
            session = Session()
            self.sessions[peer_id] = session
        if now - session.last_seen > self.config.session_ttl_hours * 3600:
            session.messages.clear()
            session.desired_date = None
            session.preferred_time = ""
            session.time_window = None
            session.time_hint = ""
            session.slots.clear()
            session.offered.clear()
            session.catalog.clear()
            session.category = ""
            session.service_id = ""
            session.consent = False
            session.pending = None
            session.booking_id = ""
            session.reschedule_from = ""
        session.last_seen = now
        return session

    def _match_service(self, text: str, session: Session) -> Service | None:
        """Ищет услугу, которую клиент назвал ЯВНО.

        Раньше «хочу маникюр» привязывало сессию к первой услуге категории
        («SPA-уход 1») с произвольной ценой — и бот записывал не то. Теперь
        категория без номера услуги не выбирает услугу за клиента.
        """
        lower = (text or "").lower()
        if not lower:
            return None
        # 1. Полное название из базы, самые длинные — первыми.
        for service in sorted(self.kb.services, key=lambda s: len(s.name), reverse=True):
            if service.name.lower() in lower:
                return service
        # 2. «Уход 6», «SPA-уход 1», «Чистка лица 5» — слово + номер.
        for match in re.finditer(r"([а-яёa-z]{3,})\s*№?\s*(\d{1,3})\b", lower):
            word, number = match.group(1), match.group(2)
            prefix = word[:4]
            for service in self.kb.services:
                head = service.name.lower().split()[0].replace("spa-", "")
                if service.name.lower().endswith(" " + number) and (
                    head.startswith(prefix) or prefix.startswith(head[:4])
                ):
                    return service
        # 3. «Второй вариант» — по каталогу, который показывали в прошлом ответе.
        # Если слоты уже показаны, «да, первый» относится к слоту, а не к услуге.
        if not (session.service_id and session.slots):
            catalog = [self.kb.by_id(item) for item in session.catalog]
            catalog = [item for item in catalog if item is not None]
            for word, index in ORDINAL_WORDS.items():
                if re.search(rf"\b{word}\b", lower) and index < len(catalog):
                    return catalog[index]
        # 4. Короткое «давайте 11», когда категория уже известна.
        if session.category:
            for number in re.findall(r"\b(\d{1,3})\b", lower):
                matches = [
                    service for service in self.kb.services
                    if service.category == session.category and service.name.endswith(" " + number)
                ]
                if len(matches) == 1:
                    return matches[0]
        return None

    def _detect_category(self, text: str) -> str:
        lower = (text or "").lower()
        # «Окрашивание бровей» не должно уходить в категорию «Волосы».
        if "бров" in lower:
            return "Брови"
        if "ресниц" in lower:
            return "Ресницы"
        categories = self.kb.detect_categories(text)
        return categories[0] if categories else ""

    @staticmethod
    def _extract_name(text: str) -> str:
        match = NAME_RE.search(text or "")
        if not match:
            return ""
        return match.group(1).strip().capitalize()[:40]

    @staticmethod
    def _parse_time_preference(text: str) -> tuple[str, tuple[int, int] | None, str]:
        """Понимает 'после обеда', 'вечером', 'утром', 'в 15:00'."""
        lower = (text or "").lower()
        exact = ""
        match = None
        for pattern in (r"\bв\s*(\d{1,2}):(\d{2})\b", r"\bк\s*(\d{1,2}):(\d{2})\b", r"\b(\d{1,2}):(\d{2})\b"):
            match = re.search(pattern, lower)
            if match:
                break
        if not match:
            match = re.search(r"\bв\s*(\d{1,2})\s*(?:час(?:а|ов)?|ч\.|утра|дня|вечера|ночи)\b", lower)
        if not match:
            # «в 15» без минут, но не «в 2 раза» и не «в 25 лет».
            candidate = re.search(r"\bв\s*(\d{1,2})\b", lower)
            if candidate and 8 <= int(candidate.group(1)) <= 22 and not re.search(
                r"\bв\s*\d{1,2}\s*(?:раз|год|лет|недел|месяц|дн|процедур|услуг)",
                lower,
            ):
                match = candidate
        if match:
            groups = match.groups()
            hour = int(groups[0])
            minute = int(groups[1]) if len(groups) > 1 and groups[1] else 0
            if 0 <= hour < 24 and 0 <= minute < 60:
                exact = f"{hour:02d}:{minute:02d}"

        window: tuple[int, int] | None = None
        hint = ""
        if "после обеда" in lower or "послеобеден" in lower:
            window, hint = (12 * 60, 24 * 60), "после обеда"
        elif "вечер" in lower:
            window, hint = (17 * 60, 24 * 60), "вечером"
        elif "утр" in lower:
            window, hint = (6 * 60, 12 * 60), "утром"
        elif "дн" in lower or "день" in lower:
            window, hint = (12 * 60, 18 * 60), "днём"

        if exact:
            hint = f"{hint} около {exact}".strip() if hint else f"около {exact}"
        return exact or "", window, hint

    @staticmethod
    def _intent(text: str) -> str:
        lower = (text or "").lower()
        if "удал" in lower and "данн" in lower:
            return "privacy_delete"
        if "отмен" in lower:
            return "cancel"
        if "перенес" in lower:
            return "reschedule"
        if any(w in lower for w in ("сколько", "цена", "стоим", "прайс")):
            return "price"
        if any(w in lower for w in ("запис", "записать", "запиши", "время", "мастер")):
            return "booking"
        return "small_talk"

    def _build_context(
        self,
        text: str,
        session: Session,
        history: dict,
        service: Service | None,
        target_date: date | None,
        slots: list[Slot],
        catalog: list[Service],
    ) -> str:
        client_lines = [
            "ДАННЫЕ КЛИЕНТА (используй, если уместно):",
            f"- найден в базе: {'да' if history.get('found') else 'нет'}",
            f"- имя: {_one_line(session.name or history.get('name') or 'неизвестно')}",
            f"- телефон: {_one_line(session.phone or 'не указан')}",
            f"- последний визит: {_one_line(history.get('last_date') or 'нет данных')}",
            f"- последняя услуга: {_one_line(history.get('last_service') or 'нет данных')}",
            f"- рекомендованная дата повтора: {_one_line(history.get('next_recommended') or 'нет данных')}",
            f"- предпочтительный мастер: {_one_line(history.get('preferred_master') or 'нет данных')}",
            f"- пожелание по времени: {_one_line(session.time_hint or 'не уточнял')}",
            f"- согласие на запись: {'да' if session.consent else 'ещё не подтвердил'}",
            "",
        ]
        if service:
            request_lines = [
                "ТЕКУЩАЯ ЗАЯВКА:",
                f"- категория: {session.category or service.category}",
                f"- услуга: id={service.service_id} | {service.name} | {service.category} | "
                f"{service.duration_min} мин | {service.price} ₽",
                f"- рекомендация: {_one_line(service.recommendation or 'нет')}",
                f"- дата: {target_date.isoformat() if target_date else 'клиент не назвал — ищи ближайшие слоты'}",
                "",
            ]
        else:
            request_lines = [
                "ТЕКУЩАЯ ЗАЯВКА:",
                f"- категория: {session.category or 'не выбрана'}",
                "- услуга ещё не выбрана: предложи 2–3 варианта из КАТАЛОГА и попроси выбрать. "
                "Не назначай услугу за клиента.",
                "",
            ]

        if slots:
            slot_lines = ["ДОСТУПНЫЕ СЛОТЫ (НАЗЫВАТЬ ТОЛЬКО ИХ; даты могут быть на соседние дни):"]
            for slot in slots:
                slot_lines.append(
                    f"- {slot.date} {slot.time} | master_id={slot.master_id} | {slot.master_name} | "
                    f"{service.name if service else ''} | {slot.duration_min} мин | "
                    f"{service.price if service else ''} ₽"
                )
        else:
            slot_lines = [
                "ДОСТУПНЫЕ СЛОТЫ:",
                "- Свободных слотов по текущему запросу НЕТ. Не называй время. "
                "Предложи лист ожидания или другую дату.",
            ]
        slot_lines.append("")

        return "\n".join(
            [self.kb.context_for(text, services=catalog), "", *client_lines, *request_lines, *slot_lines]
        )

    @staticmethod
    def _date_phrase(text: str, target: date | None) -> str:
        lower = (text or "").lower()
        if "послезавтра" in lower:
            return "на послезавтра"
        if "завтра" in lower:
            return "на завтра"
        if "сегодня" in lower:
            return "на сегодня"
        if ("следующ" in lower or "будущ" in lower) and "недел" in lower:
            return "на следующей неделе"
        if "эт" in lower and "недел" in lower:
            return "на этой неделе"
        if "выходн" in lower:
            return "на выходных"
        if target:
            return f"на {pretty_date(target.isoformat())}"
        return ""

    def _catalog_answer(self, session: Session, catalog: list[Service], text: str) -> str:
        """Детерминированный ответ, когда названа категория, но не услуга."""
        if not catalog:
            return "Подскажите, пожалуйста, что хочется сделать — волосы, ногти, лицо, брови или ресницы?"
        category = session.category or "услуг"
        phrase = self._date_phrase(text, session.desired_date)
        lead = f"{session.name}, " if session.name else ""
        lines = [f"{lead}по направлению «{category}»{(' ' + phrase) if phrase else ''} есть варианты:"]
        for item in catalog[:3]:
            lines.append(f"• {item.name} — {item.duration_min} мин, {item.price} ₽")
        lines.append("Напишите «первый», «второй» или «третий» — под него сразу покажу свободное время и мастера.")
        return "\n".join(lines)

    def _fallback(
        self,
        service: Service | None,
        slots: list[Slot],
        hint: str = "",
        catalog_text: str = "",
    ) -> str:
        lead = f"Конечно, ищу {hint}" if hint else "Смотрю"
        if slots and service:
            lines = [f"{lead} — вот что свободно:"]
            for slot in slots:
                lines.append(
                    f"• {pretty_date(slot.date)}, {slot.time} — {slot.master_name}, "
                    f"{service.name}, {service.duration_min} мин, {service.price} ₽"
                )
            lines.append("Какой вариант зафиксировать?")
            return "\n".join(lines)
        if service:
            return (
                f"{lead}, но свободного времени на ближайшую неделю не нашла. "
                "Могу поставить вас в лист ожидания — на какую дату и время вас записать в ожидание?"
            )
        if catalog_text:
            return catalog_text
        return "Подскажите, пожалуйста, что хочется сделать — волосы, ногти, лицо, брови или ресницы?"

    @staticmethod
    def _reply_dates(text: str, config: Config) -> list[date]:
        """Даты, которые модель сама вставила в ответ (для проверки со слотами)."""
        lower = (text or "").lower()
        today = datetime.now(ZoneInfo(config.timezone)).date()
        result: list[date] = []
        for match in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", lower):
            try:
                result.append(date(int(match.group(1)), int(match.group(2)), int(match.group(3))))
            except ValueError:
                pass
        for match in re.finditer(r"\b(\d{1,2})\s+([а-яё]+)", lower):
            month = next(
                (number for prefix, number in MONTHS.items() if match.group(2).startswith(prefix)),
                None,
            )
            if not month:
                continue
            try:
                result.append(date(today.year, month, int(match.group(1))))
            except ValueError:
                pass
        return result

    @classmethod
    def _wrong_weekday(cls, text: str, config: Config) -> bool:
        """Ловит «Суббота, 25 ноября», когда 25 число — среда."""
        lower = (text or "").lower()
        for match in REPLY_WEEKDAY_RE.finditer(lower):
            tail = lower[match.end(): match.end() + 30]
            dates = cls._reply_dates(tail, config)
            if dates and dates[0].weekday() != WEEKDAYS[match.group(1).lower()]:
                return True
        return False

    @staticmethod
    def _clean_reply(reply: str) -> str:
        cleaned = BOOKING_RE.sub("", reply)
        cleaned = WAITLIST_RE.sub("", cleaned)
        cleaned = ESCALATE_RE.sub("", cleaned)
        cleaned = PRIVACY_RE.sub("", cleaned)
        cleaned = re.sub(r"<<<.*?>>>", "", cleaned, flags=re.DOTALL)
        # VK не рендерит Markdown — убираем звёздочки, решётки и бэктики.
        cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned, flags=re.DOTALL)
        cleaned = re.sub(r"(?m)^\s*#{1,6}\s*", "", cleaned)
        cleaned = cleaned.replace("`", "")
        cleaned = re.sub(r"^\s*Ирина\s*:\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()

    def _preferred_master_id(self, history: dict) -> str | None:
        preferred = str(history.get("preferred_master") or "")
        return next((m.id for m in self.scheduler.masters if m.name == preferred), None)

    @staticmethod
    def _build_slot(service: Service, date_iso: str, time_value: str, master_id: str, master_name: str) -> Slot:
        start_min = int(time_value[:2]) * 60 + int(time_value[3:])
        return Slot(
            date=date_iso,
            time=time_value,
            master_id=master_id,
            master_name=master_name,
            duration_min=service.duration_min,
            start_min=start_min,
            end_min=start_min + service.duration_min,
        )

    @staticmethod
    def _pending_payload(service: Service, slot: Slot, name: str, phone: str, wishes: str) -> dict[str, str]:
        return {
            "service_id": service.service_id,
            "date": slot.date,
            "time": slot.time,
            "master_id": slot.master_id,
            "master_name": slot.master_name,
            "name": name,
            "phone": phone,
            "wishes": wishes,
        }

    @staticmethod
    def _booking_answer(service: Service, slot: Slot, name: str, booking_id: str, rescheduled: bool, duplicate: bool) -> str:
        if duplicate:
            return (
                f"У вас уже есть эта запись: {pretty_date(slot.date)} в {slot.time}, "
                f"мастер — {slot.master_name}, услуга — {service.name}. Номер {booking_id}. "
                "Если нужно другое время, напишите «перенести» — подберу."
            )
        head = "Перенесла вашу запись: " if rescheduled else f"Готово, {name}! Записала вас на "
        answer = (
            f"{head}{pretty_date(slot.date)} в {slot.time}, мастер — {slot.master_name}: "
            f"{service.name}, {service.duration_min} мин, {service.price} ₽. "
            f"Номер записи {booking_id}."
        )
        recommendation = (service.recommendation or "").strip().rstrip(".")
        if recommendation:
            answer += f" {recommendation}."
        return answer + " Если планы изменятся — просто напишите."

    def _commit(
        self,
        session: Session,
        service: Service,
        slot: Slot,
        name: str,
        phone: str,
        wishes: str,
        peer_hash: str,
    ) -> str:
        duplicate = bool(self.store.find_duplicate_booking(phone, slot.date, slot.time, service.name))
        booking_id = self.store.commit_booking(
            service=service,
            slot=slot,
            name=name,
            phone=phone,
            wishes=wishes,
            reminder=session.reminder,
            peer_hash=peer_hash,
        )
        rescheduled = False
        if session.reschedule_from and session.reschedule_from != booking_id:
            rescheduled = self.store.mark_rescheduled(session.reschedule_from, peer_hash)

        # Уведомление администратору не должно ломать подтверждение клиенту.
        if self.booking_notifier and not duplicate:
            try:
                client_link = f"https://vk.com/id{session.peer_id}" if session.peer_id > 0 else ""
                self.booking_notifier({
                    "booking_id": booking_id,
                    "type": "перенос" if rescheduled else "новая",
                    "client": name or session.name or "Клиент",
                    "phone": phone or session.phone,
                    "service": f"{service.name} ({service.category})",
                    "when": f"{pretty_date(slot.date)}, {slot.time}",
                    "master": slot.master_name,
                    "duration": f"{service.duration_min} мин",
                    "price": f"{service.price} ₽",
                    "wishes": wishes or "-",
                    "client_link": client_link,
                })
            except Exception:
                log.exception("Не удалось уведомить администратора о записи")

        session.phone = phone or session.phone
        session.name = name or session.name
        session.booking_id = booking_id
        session.pending = None
        session.consent = False
        session.offered.clear()
        session.slots = []
        session.reschedule_from = ""
        session.desired_date = None
        session.preferred_time = ""
        session.time_window = None
        session.time_hint = ""
        answer = self._booking_answer(service, slot, name, booking_id, rescheduled, duplicate)
        session.add("assistant", answer)
        return answer

    def _try_pending(self, session: Session, peer_hash: str) -> str | None:
        pending = session.pending
        if not pending or not session.consent:
            return None
        service = self.kb.by_id(pending.get("service_id", ""))
        if service is None:
            session.pending = None
            return None
        date_iso = pending.get("date", "")
        time_value = pending.get("time", "")
        master_id = pending.get("master_id", "")
        if not (date_iso and time_value and master_id) or not self.scheduler.is_free(
            service, date_iso, time_value, master_id
        ):
            session.pending = None
            return None
        slot = self._build_slot(service, date_iso, time_value, master_id, pending.get("master_name", ""))
        return self._commit(
            session,
            service,
            slot,
            pending.get("name") or session.name or "Клиент",
            pending.get("phone") or session.phone,
            pending.get("wishes", ""),
            peer_hash,
        )

    def _confirm_visible_slot(
        self,
        session: Session,
        text: str,
        lower: str,
        phone: str,
        asked_question: bool,
        peer_hash: str,
    ) -> str | None:
        """«Да» после показа слотов фиксируется без участия модели.

        Раньше подтверждение зависело от служебного токена GigaChat. Модель
        могла потерять service_id и ответить «Не нашла такую услугу в прайсе»,
        хотя услуга и слот уже были показаны клиенту.
        """
        if not session.consent or asked_question or session.pending:
            return None
        if not session.service_id or not session.slots:
            return None
        service = self.kb.by_id(session.service_id)
        if service is None:
            return None

        slot = session.slots[0]
        for word, index in ORDINAL_WORDS.items():
            if re.search(rf"\b{word}\b", lower) and index < len(session.slots):
                slot = session.slots[index]
                break
        else:
            for raw in re.findall(r"\b([1-9]\d?)\b", text):
                index = int(raw) - 1
                if 0 <= index < len(session.slots):
                    slot = session.slots[index]
                    break

        if not self.scheduler.is_free(service, slot.date, slot.time, slot.master_id):
            fresh = self.scheduler.find_slots(
                service,
                session.desired_date or date.fromisoformat(slot.date),
                days=7,
                exclude=session.offered,
                preferred_time=session.preferred_time,
                time_window=session.time_window,
            )
            session.slots = fresh
            answer = self._fallback(service, fresh, session.time_hint)
            session.add("assistant", answer)
            return answer

        if not phone:
            session.pending = self._pending_payload(service, slot, session.name or "Клиент", "", "")
            answer = "Чтобы закрепить за вами это время, нужен номер телефона. Напишите его — и я сразу внесу запись 🙂"
            session.add("assistant", answer)
            return answer

        return self._commit(
            session,
            service,
            slot,
            session.name or "Клиент",
            phone,
            "",
            peer_hash,
        )

    def _handle_booking_token(
        self,
        reply: str,
        session: Session,
        slots: list[Slot],
        previous_slots: list[Slot],
        phone: str,
        peer_hash: str,
    ) -> str | None:
        match = BOOKING_RE.search(reply)
        if not match:
            return None
        service_id, date_iso, raw_time, master_id, raw_name, raw_phone, raw_wishes = match.groups()
        time_value = normalize_time(raw_time) or raw_time
        chosen_service = self.kb.by_id(service_id)
        if chosen_service is None:
            answer = "Не нашла такую услугу в прайсе. Подскажите, какой из вариантов выбрать?"
            session.add("assistant", answer)
            return answer

        current_service = self.kb.by_id(session.service_id) if session.service_id else None
        if current_service and chosen_service.service_id != current_service.service_id:
            answer = self._fallback(current_service, slots, session.time_hint)
            session.add("assistant", answer)
            return answer
        if current_service is None and session.category and chosen_service.category != session.category:
            answer = self._fallback(None, [], session.time_hint)
            session.add("assistant", answer)
            return answer

        chosen_phone = normalize_phone(raw_phone) or phone or session.phone
        chosen_name = _one_line(raw_name, 40).strip(" -") or session.name
        if not chosen_name or chosen_name.lower() in {"клиент", "гость"}:
            chosen_name = session.name or "Клиент"
        wishes = "" if raw_wishes.strip() in {"", "-"} else raw_wishes.strip()[:300]

        if session.booking_id:
            existing = self.store.get_booking(session.booking_id)
            same_slot = bool(
                existing
                and str(existing.get("дата", "")) == date_iso
                and str(existing.get("время_начала", "")) == time_value
            )
            if same_slot and str(existing.get("услуга", "")) == chosen_service.name:
                answer = (
                    f"У вас уже есть запись на {pretty_date(str(existing.get('дата', '')))} "
                    f"в {existing.get('время_начала', '')} — {existing.get('услуга', '')}. "
                    "Если нужно поменять время, напишите «перенести»."
                )
                session.add("assistant", answer)
                return answer

        candidates = list(slots) + list(previous_slots)
        slot = next(
            (item for item in candidates if item.date == date_iso and item.time == time_value and item.master_id == master_id),
            None,
        )
        if slot is None:
            fresh = self.scheduler.find_slots(
                chosen_service,
                session.desired_date or date.fromisoformat(date_iso),
                exclude=session.offered,
                preferred_master_id=self._preferred_master_id({}),
                preferred_time=session.preferred_time,
                time_window=session.time_window,
            )
            answer = self._fallback(chosen_service, fresh, session.time_hint)
            session.slots = fresh
            session.add("assistant", answer)
            return answer

        if not chosen_phone:
            session.pending = self._pending_payload(chosen_service, slot, chosen_name, "", wishes)
            answer = "Чтобы закрепить за вами это время, нужен номер телефона. Напишите его — и я сразу внесу запись 🙂"
            session.add("assistant", answer)
            return answer

        free = self.scheduler.is_free(chosen_service, date_iso, time_value, master_id)
        if not free:
            fresh = self.scheduler.find_slots(
                chosen_service,
                session.desired_date or date.fromisoformat(date_iso),
                exclude=session.offered,
                preferred_time=session.preferred_time,
                time_window=session.time_window,
            )
            answer = self._fallback(chosen_service, fresh, session.time_hint)
            session.slots = fresh
            session.add("assistant", answer)
            return answer

        if not session.consent:
            session.pending = self._pending_payload(chosen_service, slot, chosen_name, chosen_phone, wishes)
            answer = (
                f"Уточню, чтобы не ошибиться: {pretty_date(date_iso)} в {time_value}, "
                f"мастер — {slot.master_name}, услуга — {chosen_service.name}? Напишите «да»."
            )
            session.add("assistant", answer)
            return answer

        return self._commit(session, chosen_service, slot, chosen_name, chosen_phone, wishes, peer_hash)

    def _handle_waitlist_token(self, reply: str, session: Session, phone: str, peer_hash: str) -> str | None:
        match = WAITLIST_RE.search(reply)
        if not match:
            return None
        service_id, date_raw, time_raw, raw_wishes = match.groups()
        service = self.kb.by_id(service_id)
        if service is None:
            return "Подскажите, на какую услугу поставить вас в лист ожидания?"
        if not phone:
            return "Оставьте номер телефона — и я поставлю вас в лист ожидания."
        date_iso = date_raw if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_raw) else (
            session.desired_date.isoformat() if session.desired_date else ""
        )
        time_value = normalize_time(time_raw) if re.fullmatch(r"\d{1,2}:\d{2}", time_raw) else ""
        wishes = "" if raw_wishes.strip() in {"", "-"} else raw_wishes.strip()[:300]
        self.store.add_waitlist_booking(
            service, date_iso, time_value, session.name or "Клиент", phone, wishes, peer_hash
        )
        when = " ".join(part for part in (pretty_date(date_iso) if date_iso else "", time_value) if part)
        answer = (
            f"Поставила вас в лист ожидания{f' на {when}' if when else ''}: {service.name}. "
            "Как только появится подходящее окно, администратор увидит заявку и свяжется."
        )
        session.add("assistant", answer)
        return answer

    def _cancel(self, session: Session, peer_hash: str) -> str:
        booking = self.store.get_booking(session.booking_id) if session.booking_id else None
        if booking is None:
            booking = self.store.find_active_booking(session.phone)
        if booking is None:
            return "Не нашла активной записи на этот номер. Напишите номер, на который записывались, — проверю."
        if self.store.mark_cancelled(str(booking.get("booking_id", "")), peer_hash):
            session.booking_id = ""
            session.pending = None
            session.consent = False
            session.reschedule_from = ""
            session.offered.clear()
            session.slots = []
            session.desired_date = None
            session.preferred_time = ""
            session.time_window = None
            session.time_hint = ""
            return "Отменила вашу запись и отметила это в таблице. Подобрать новое время?"
        return "Не получилось отменить запись — уточню у администратора и вернусь."

    def _start_reschedule(self, session: Session) -> str:
        booking = self.store.get_booking(session.booking_id) if session.booking_id else None
        if booking is None:
            booking = self.store.find_active_booking(session.phone)
        if booking is None:
            return "Не нашла активной записи на этот номер. Напишите номер, на который записывались, — проверю."
        session.reschedule_from = str(booking.get("booking_id", ""))
        session.booking_id = ""
        session.pending = None
        session.consent = False
        session.offered.clear()
        session.slots = []
        old_service = next(
            (item for item in self.kb.services if item.name == str(booking.get("услуга", ""))), None
        )
        if old_service:
            session.service_id = old_service.service_id
            session.category = old_service.category
        session.desired_date = None
        session.preferred_time = ""
        session.time_window = None
        session.time_hint = ""
        old_date = str(booking.get("дата", ""))
        return (
            f"Хорошо, перенесём запись{f' с {pretty_date(old_date)}' if old_date else ''}. "
            "На какую дату и время посмотреть? Могу показать ближайшие свободные."
        )

    def handle(self, peer_id: int, raw_text: str) -> str:
        text = sanitize_text(raw_text, self.config.max_message_chars)
        if not text:
            return "Не расслышала вас 🙂 Напишите ещё раз."

        peer_hash = hash_peer(peer_id)
        if not self.rate_limiter.allow(peer_id):
            log.warning("rate_limit peer=%s", peer_hash)
            return "Давайте чуть помедленнее 🙂 Я здесь, напишите через минуту."

        session = self._get_session(peer_id)
        session.peer_id = peer_id
        lower = text.lower()
        state_changed = False
        previous_slots = list(session.slots)
        asked_question = "?" in lower or any(
            word in lower for word in ("как ", "можно ли", "что будет", "какие условия", "а если", "почему")
        )
        typed_phone = normalize_phone(text)

        # Удаление данных — детерминированно. Обезличиваем только номер,
        # который клиент оставлял в ЭТОМ чате: иначе любой мог бы ввести чужой.
        if "удал" in lower and ("данн" in lower or "номер" in lower or "телефон" in lower):
            target = session.phone or typed_phone
            if not target and session.booking_id:
                booking = self.store.get_booking(session.booking_id)
                target = normalize_phone(str(booking.get("телефон", ""))) if booking else None
            if typed_phone and target and typed_phone != target:
                return (
                    "Этот номер не совпадает с тем, который вы оставляли в этом чате. "
                    "Напишите номер, указанный при записи, — обезличу только его."
                )
            if not target:
                return "Напишите номер, который оставляли при записи, — обезличу только его."
            removed = self.store.anonymize_client(target, peer_hash)
            self.sessions.pop(peer_id, None)
            if removed:
                return (
                    "Удаление данных выполнено — я обезличила ваши записи в таблице. "
                    "Больше хранить ничего не буду."
                )
            return "Очистила наш диалог. Если вы оставляли номер, напишите его — обезличу и записи в таблице."

        # --- Пожелание по времени ---
        exact_time, time_window, time_hint = self._parse_time_preference(text)
        if exact_time:
            if exact_time != session.preferred_time or session.time_window is not None:
                state_changed = True
            session.preferred_time = exact_time
            session.time_window = None
        elif time_window:
            if time_window != session.time_window:
                state_changed = True
            session.preferred_time = ""
            session.time_window = time_window
        if time_hint:
            session.time_hint = time_hint

        # --- Услуга и категория ---
        guessed = self._match_service(text, session)
        if guessed:
            if guessed.service_id != session.service_id:
                state_changed = True
            session.service_id = guessed.service_id
            session.category = guessed.category
        else:
            category = self._detect_category(text)
            if category and category != session.category:
                session.category = category
                session.service_id = ""
                state_changed = True

        current_service = self.kb.by_id(session.service_id) if session.service_id else None
        if current_service:
            current_head = current_service.name.split()[0].lower().replace("spa-", "")
            for item in self.kb.services:
                head = item.name.split()[0].lower().replace("spa-", "")
                if len(head) >= 4 and head != current_head and head in lower:
                    # «Нет, хочу педикюр» — не держимся за старую услугу.
                    session.service_id = ""
                    current_service = None
                    state_changed = True
                    break

        # --- Дата ---
        parsed_date = parse_target_date(text, self.config)
        if parsed_date and parsed_date != session.desired_date:
            session.desired_date = parsed_date
            state_changed = True

        if state_changed:
            session.consent = False
            session.pending = None
            session.offered.clear()
            session.slots = []

        # Согласие засчитываем, только если клиент уже видел слоты (или это
        # уточнение без смены услуги/даты/времени). Иначе «давайте второй»
        # превращалось в согласие записаться на ещё не показанное время.
        if CONSENT_RE.search(lower) and (previous_slots or not state_changed):
            session.consent = True
        if REJECT_RE.search(lower):
            session.offered.update((slot.date, slot.time, slot.master_id) for slot in session.slots)
            session.consent = False
            session.pending = None

        # --- Контакты ---
        phone = typed_phone or session.phone
        if phone:
            session.phone = phone
        name = self._extract_name(text)
        if name:
            session.name = name
        if re.search(r"(не надо напоминать|не нужно напоминать|без напоминаний)", lower):
            session.reminder = False
        elif re.search(r"(напомни|напоминание|напомнить)", lower):
            session.reminder = True
        history = self.store.get_client_history(phone)
        if history.get("name") and not session.name:
            session.name = str(history["name"])

        if session.pending and not session.consent and (asked_question or REJECT_RE.search(lower)):
            session.pending = None

        # --- Отмена и перенос ---
        if CANCEL_RE.search(lower) and not RESCHEDULE_RE.search(lower) and not asked_question:
            return self._cancel(session, peer_hash)
        if RESCHEDULE_RE.search(lower) and not asked_question:
            return self._start_reschedule(session)

        # --- «Да» на уже показанные слоты подтверждаем сами, без GigaChat ---
        visible_answer = self._confirm_visible_slot(
            session, text, lower, phone, asked_question, peer_hash
        )
        if visible_answer:
            return visible_answer

        # --- Если клиент уже сказал «да» на показанный слот, не ждём модель ---
        pending_answer = self._try_pending(session, peer_hash)
        if pending_answer:
            return pending_answer

        # --- Слоты ---
        service = self.kb.by_id(session.service_id) if session.service_id else None
        today = datetime.now(ZoneInfo(self.config.timezone)).date()
        slots: list[Slot] = []
        if service:
            slots = self.scheduler.find_slots(
                service,
                session.desired_date or today,
                days=7,
                exclude=session.offered,
                preferred_master_id=self._preferred_master_id(history),
                preferred_time=session.preferred_time,
                time_window=session.time_window,
            )
        session.slots = slots
        usable_previous = [] if state_changed else previous_slots

        # --- Каталог для модели: выбранная услуга + соседние из категории ---
        catalog = self.kb.catalog_for(text, category=session.category, service=service, limit=6)
        session.catalog = [item.service_id for item in catalog]

        # Категория уже известна, а конкретная услуга — нет: отвечаем каталогом
        # детерминированно. Раньше модель в этом случае переспрашивала
        # «что хочется сделать» или выдумывала «нет свободных слотов».
        catalog_answer = (
            self._catalog_answer(session, catalog, text)
            if not service and session.category else ""
        )
        if catalog_answer and (state_changed or CONSENT_RE.search(lower)):
            session.add("assistant", catalog_answer)
            return catalog_answer

        system_prompt = "\n".join([
            self.static_prompt,
            "",
            RUNTIME_ADDENDUM,
            "",
            self._build_context(text, session, history, service, session.desired_date, slots, catalog),
        ])
        session.add("user", text)
        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(session.messages[-self.config.max_history * 2:])

        try:
            reply = self.ai.chat(messages)
        except Exception:
            log.exception("GigaChat недоступен, используется безопасный ответ")
            answer = self._fallback(service, slots, session.time_hint, catalog_answer)
            session.add("assistant", answer)
            return answer

        privacy = PRIVACY_RE.search(reply)
        if privacy:
            target = session.phone
            if not target:
                answer = "Напишите номер, который оставляли при записи, — обезличу только его."
                session.add("assistant", answer)
                return answer
            removed = self.store.anonymize_client(target, peer_hash)
            self.sessions.pop(peer_id, None)
            return (
                "Обезличила ваши данные в таблице — больше их не храним."
                if removed
                else "Очистила диалог. Уточните номер, если нужно удалить и записи в таблице."
            )

        booking_answer = self._handle_booking_token(
            reply, session, slots, usable_previous, phone, peer_hash
        )
        if booking_answer is not None:
            return booking_answer

        waitlist_answer = self._handle_waitlist_token(reply, session, phone, peer_hash)
        if waitlist_answer is not None:
            return waitlist_answer

        escalate = ESCALATE_RE.search(reply)
        if escalate:
            reason = _one_line(escalate.group(1), 120)
            self.store.append_log(
                peer_hash, "escalate", reason, "requires_manager", requires_manager=True
            )
            cleaned = self._clean_reply(reply)
            answer = cleaned or "Уточню у администратора и вернусь с точным ответом."
            session.add("assistant", answer)
            return answer

        cleaned = self._clean_reply(reply)
        allowed_times = {slot.time for slot in slots}
        allowed_times.update(slot.time for slot in usable_previous)
        # Часы работы разрешаем упоминать только в разговоре о графике,
        # иначе «10:00» снова проскочит как утренний слот после отказа.
        if any(word in cleaned.lower() for word in ("работ", "график", "час", "открыт", "закрыва")):
            allowed_times.add(f"{self.config.work_start // 60:02d}:{self.config.work_start % 60:02d}")
            allowed_times.add(f"{self.config.work_end // 60:02d}:{self.config.work_end % 60:02d}")
        if session.preferred_time:
            allowed_times.add(session.preferred_time)
        mentioned_times = find_times(cleaned) - allowed_times
        mentioned_prices = find_prices(cleaned) - self.kb.prices
        # Модель иногда берёт время из реальных слотов, но приклеивает к нему
        # «вчерашнюю» дату («Суббота, 25 ноября» вместо 27-го). Проверяем даты
        # отдельно: называть можно только даты из слотов или запрос клиента.
        allowed_dates = {slot.date for slot in slots}
        allowed_dates.update(slot.date for slot in usable_previous)
        if session.desired_date:
            allowed_dates.add(session.desired_date.isoformat())
        mentioned_dates = self._reply_dates(cleaned, self.config)
        bad_dates = [item for item in mentioned_dates if item.isoformat() not in allowed_dates]
        wrong_weekday = self._wrong_weekday(cleaned, self.config)
        if mentioned_times or mentioned_prices or bad_dates or wrong_weekday:
            log.warning(
                "model_hallucination peer=%s times=%s prices=%s dates=%s wrong_weekday=%s",
                peer_hash,
                mentioned_times,
                mentioned_prices,
                [item.isoformat() for item in bad_dates],
                wrong_weekday,
            )
            answer = self._fallback(service, slots, session.time_hint, catalog_answer)
            session.add("assistant", answer)
            return answer

        if not cleaned:
            cleaned = self._fallback(service, slots, session.time_hint, catalog_answer)
        session.add("assistant", cleaned)
        return cleaned
