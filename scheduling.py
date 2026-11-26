"""Проверка реальной занятости мастеров и генерация свободных слотов."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from config import Config
from knowledge import Service
from security import normalize_time

# Основы слов, чтобы ловить и именительный, и винительный падеж:
# «суббота» / «в субботу», «пятница» / «в пятницу», «среда» / «в среду».
WEEKDAYS = {
    "понедельник": 0, "вторник": 1, "сред": 2,
    "четверг": 3, "пятниц": 4, "суббот": 5, "воскресен": 6,
}
MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "май": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
SPECIALTY_BY_CATEGORY = {
    "Волосы": {"hair", "color"},
    "Ногти": {"nail"},
    "Лицо": {"skin"},
    "Брови": {"brow_lash"},
    "Ресницы": {"brow_lash"},
}
# «Ботокс волос» — уходовая процедура, её делает и стилист, поэтому в цвет
# она не попадает. Иначе услуга ошибочно уходит только колористу.
COLOR_KEYWORDS = ("окрашив", "мелиров", "тониров", "цвет")


@dataclass(frozen=True)
class Master:
    id: str
    name: str
    specialties: frozenset[str]
    active: bool = True


@dataclass(frozen=True)
class Slot:
    date: str
    time: str
    master_id: str
    master_name: str
    duration_min: int
    start_min: int
    end_min: int


def load_masters(path) -> list[Master]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    result: list[Master] = []
    seen: set[str] = set()
    for item in payload.get("masters", []):
        master_id = str(item.get("id", "")).strip()
        name = str(item.get("name", "")).strip()
        if not master_id or not name or master_id in seen:
            continue
        seen.add(master_id)
        result.append(
            Master(
                id=master_id,
                name=name,
                specialties=frozenset(str(s).strip() for s in item.get("specialties", [])),
                active=bool(item.get("active", True)),
            )
        )
    return result


def _now(config: Config) -> datetime:
    return datetime.now(ZoneInfo(config.timezone))


def parse_target_date(text: str, config: Config) -> date | None:
    """Понимает 'сегодня', 'завтра', 'послезавтра', 'на следующей неделе', 'в субботу', даты."""
    lower = (text or "").lower()
    today = _now(config).date()

    if "послезавтра" in lower:
        return today + timedelta(days=2)
    if "завтра" in lower:
        return today + timedelta(days=1)
    if "сегодня" in lower:
        return today
    if "через недел" in lower:
        return today + timedelta(days=7)
    if ("следующ" in lower or "будущ" in lower) and "недел" in lower:
        # Понедельник следующей недели: find_slots проскользит 7 дней вперёд.
        return today + timedelta(days=7 - today.weekday())
    if "эт" in lower and "недел" in lower:
        return today

    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", lower)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None

    named = re.search(r"\b(\d{1,2})\s+([а-яё]+)", lower)
    if named:
        day = int(named.group(1))
        month_word = named.group(2)
        month = next(
            (number for prefix, number in MONTHS.items() if month_word.startswith(prefix)),
            None,
        )
        if month:
            year = today.year
            try:
                candidate = date(year, month, day)
            except ValueError:
                return None
            if candidate < today:
                candidate = candidate.replace(year=year + 1)
            return candidate

    dotted = re.search(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b", lower)
    if dotted:
        day, month = int(dotted.group(1)), int(dotted.group(2))
        year_raw = dotted.group(3)
        year = int(year_raw) if year_raw else today.year
        if year_raw and len(year_raw) == 2:
            year += 2000
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if not year_raw and candidate < today:
            candidate = candidate.replace(year=year + 1)
        return candidate

    if "выходн" in lower:
        delta = (5 - today.weekday()) % 7  # ближайшая суббота, включая сегодня
        return today + timedelta(days=delta)
    for word, target_weekday in WEEKDAYS.items():
        if word in lower:
            delta = (target_weekday - today.weekday()) % 7
            if "следующ" in lower or "будущ" in lower:
                delta += 7
            return today + timedelta(days=delta)
    return None


def _required_specialties(service: Service) -> frozenset[str]:
    name = service.name.lower()
    if service.category == "Волосы" and any(word in name for word in COLOR_KEYWORDS):
        return frozenset({"color"})
    return frozenset(SPECIALTY_BY_CATEGORY.get(service.category, set()))


class SlotManager:
    def __init__(self, config: Config, masters: list[Master], store) -> None:
        self.config = config
        self.masters = masters
        self.store = store

    def _eligible_masters(self, service: Service, preferred: str | None = None) -> list[Master]:
        needed = _required_specialties(service)
        eligible = [
            master for master in self.masters
            if master.active and (not needed or needed & master.specialties)
        ]
        if preferred:
            eligible.sort(key=lambda m: (m.id != preferred, m.name))
        return eligible

    def available(
        self,
        service: Service,
        target_date: date,
        limit: int | None = None,
        preferred_master_id: str | None = None,
        preferred_time: str | None = None,
        time_window: tuple[int, int] | None = None,
        exclude: set[tuple[str, str, str]] | None = None,
    ) -> list[Slot]:
        """Свободные слоты с учётом пожелания 'после обеда', 'вечером', 'в 15:00'.

        exclude — набор (дата, время, master_id), которые клиент уже отверг.
        """
        limit = limit or self.config.max_slots
        exclude = exclude or set()
        today = _now(self.config).date()
        if target_date < today:
            return []

        now = _now(self.config)
        now_min = now.hour * 60 + now.minute
        lead_time = 15
        results: list[Slot] = []

        for master in self._eligible_masters(service, preferred_master_id):
            busy = self.store.busy_intervals(target_date.isoformat(), master.id)
            start = self.config.work_start
            while start + service.duration_min <= self.config.work_end:
                end = start + service.duration_min
                if target_date == today and start < now_min + lead_time:
                    start += self.config.slot_step
                    continue
                buffer = self.config.booking_buffer
                overlap = any(
                    start < (busy_end + buffer) and (start_min - buffer) < end
                    for start_min, busy_end in busy
                )
                slot_time = f"{start // 60:02d}:{start % 60:02d}"
                if not overlap and (target_date.isoformat(), slot_time, master.id) not in exclude:
                    results.append(
                        Slot(
                            date=target_date.isoformat(),
                            time=slot_time,
                            master_id=master.id,
                            master_name=master.name,
                            duration_min=service.duration_min,
                            start_min=start,
                            end_min=end,
                        )
                    )
                start += self.config.slot_step

        if time_window:
            window_start, window_end = time_window
            results = [s for s in results if window_start <= s.start_min < window_end]

        normalized_time = normalize_time(preferred_time) if preferred_time else None
        if normalized_time:
            target = int(normalized_time[:2]) * 60 + int(normalized_time[3:])
            # Сначала слоты после желаемого времени, затем ближайшие до него.
            results.sort(
                key=lambda s: (
                    0 if s.start_min >= target else 1,
                    abs(s.start_min - target),
                    s.time,
                    s.master_name,
                )
            )
        else:
            results.sort(key=lambda s: (s.time, s.master_name))

        return results[:limit]

    def find_slots(
        self,
        service: Service,
        start_date: date,
        days: int = 7,
        limit: int | None = None,
        exclude: set[tuple[str, str, str]] | None = None,
        preferred_master_id: str | None = None,
        preferred_time: str | None = None,
        time_window: tuple[int, int] | None = None,
    ) -> list[Slot]:
        """Ближайшие слоты, начиная с даты клиента, с переходом на соседние дни.

        Раньше бот умел смотреть только один день. Если там было пусто, диалог
        упирался в «нет времени» и повторял одно и то же. Теперь ищем вперёд.
        """
        limit = limit or self.config.max_slots
        exclude = exclude or set()
        found: list[Slot] = []
        seen: set[tuple[str, str]] = set()
        for offset in range(max(days, 1)):
            day = start_date + timedelta(days=offset)
            for slot in self.available(
                service,
                day,
                limit=max(limit * 4, limit),
                preferred_master_id=preferred_master_id,
                preferred_time=preferred_time,
                time_window=time_window,
                exclude=exclude,
            ):
                # Не показываем «10:00, 10:00, 10:30» — только разные времена.
                key = (slot.date, slot.time)
                if key in seen:
                    continue
                seen.add(key)
                found.append(slot)
                if len(found) >= limit:
                    return found
        return found

    def is_free(
        self,
        service: Service,
        target_date: str,
        time_value: str,
        master_id: str,
        exclude_booking_id: str | None = None,
    ) -> bool:
        normalized = normalize_time(time_value)
        if not normalized:
            return False
        try:
            target = date.fromisoformat(target_date)
        except ValueError:
            return False
        if target < _now(self.config).date():
            return False
        master = next((m for m in self.masters if m.id == master_id and m.active), None)
        if master is None or master.id not in {m.id for m in self._eligible_masters(service)}:
            return False

        start = int(normalized[:2]) * 60 + int(normalized[3:])
        end = start + service.duration_min
        if start < self.config.work_start or end > self.config.work_end:
            return False
        if target == _now(self.config).date() and start < _now(self.config).hour * 60 + _now(self.config).minute + 15:
            return False
        busy = self.store.busy_intervals(target_date, master_id, exclude_booking_id=exclude_booking_id)
        buffer = self.config.booking_buffer
        return not any(
            start < (busy_end + buffer) and (start_min - buffer) < end
            for start_min, busy_end in busy
        )
