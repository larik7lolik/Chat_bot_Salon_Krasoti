"""Безопасное хранение записей в Excel.

Все пользовательские значения проходят через safe_cell (защита от formula
injection). Запись идёт через временный файл + os.replace, чтобы не повредить
таблицу при сбое. Поля менеджера ботом не заполняются.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook

from knowledge import Service
from scheduling import Master, Slot
from security import normalize_phone, safe_cell

log = logging.getLogger(__name__)

BOOKING_HEADERS = [
    "booking_id", "visit_id", "created_at", "channel", "client_id",
    "имя", "телефон", "мастер_id", "категория", "услуга", "услуга_id",
    "мастер", "дата", "время_начала", "длительность_мин", "цена", "валюта",
    "статус", "пожелания", "напоминание", "следующая_дата",
    "статус_менеджера", "комментарий_менеджера",
]
CLIENT_HEADERS = [
    "client_id", "имя", "телефон", "первый_визит", "последний_визит",
    "последняя_услуга", "предпочтительный_мастер", "интервал_рекомендации",
    "согласие_на_напоминание", "примечание",
]
WAITLIST_HEADERS = BOOKING_HEADERS + [
    "желаемая_дата", "желаемое_время", "дата_добавления", "уведомлён",
]
LOG_HEADERS = [
    "timestamp", "peer_hash", "intent", "bot_answer", "tool_called",
    "result", "requires_manager",
]
MASTER_HEADERS = ["id", "имя", "специализации", "активен"]

ACTIVE_STATUSES = {"подтверждена", "предзапись"}


def _read_phone(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).lstrip("'").strip()
    return normalize_phone(text)


def next_visit_date(last_date_iso: str, recommendation: str) -> str | None:
    """Оценка даты повторного визита из колонки Рекомендация базы знаний."""
    try:
        last = date.fromisoformat(last_date_iso)
    except (ValueError, TypeError):
        return None
    lower = (recommendation or "").lower()
    numbers = [int(n) for n in re.findall(r"\d+", lower)]
    if not numbers:
        return None
    if "месяц" in lower:
        weeks = sum(numbers) / len(numbers) * 4
    elif "нед" in lower or "недель" in lower:
        weeks = sum(numbers) / len(numbers)
    else:
        return None
    if weeks <= 0:
        return None
    return (last + timedelta(days=round(weeks * 7))).isoformat()


class ExcelStore:
    def __init__(self, path: Path, timezone: str) -> None:
        self.path = path
        self.timezone = timezone
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            self._create_workbook()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def _now(self) -> str:
        return datetime.now(ZoneInfo(self.timezone)).strftime("%Y-%m-%d %H:%M")

    def _create_workbook(self) -> None:
        wb = Workbook()
        wb.remove(wb.active)
        for name, headers in (
            ("Записи", BOOKING_HEADERS),
            ("Клиенты", CLIENT_HEADERS),
            ("Лист ожидания", WAITLIST_HEADERS),
            ("Лог", LOG_HEADERS),
            ("Мастера", MASTER_HEADERS),
        ):
            ws = wb.create_sheet(name)
            ws.append(headers)
        self._save(wb)

    def _save(self, wb: Workbook) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        wb.save(tmp)
        os.replace(tmp, self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def _load(self) -> Workbook:
        return load_workbook(self.path)

    @staticmethod
    def _ensure_headers(ws, headers: list[str]) -> None:
        current = [cell.value for cell in ws[1]] if ws.max_row else []
        if current == headers:
            return
        if not current or all(v is None for v in current):
            ws.delete_rows(1)
            ws.append(headers)
            return
        for index, header in enumerate(headers, 1):
            if header not in current:
                ws.cell(row=1, column=len(current) + 1, value=header)
                current.append(header)

    def sync_masters(self, masters: list[Master]) -> None:
        with self._lock:
            wb = self._load()
            ws = wb["Мастера"] if "Мастера" in wb.sheetnames else wb.create_sheet("Мастера")
            self._ensure_headers(ws, MASTER_HEADERS)
            ws.delete_rows(2, max(ws.max_row - 1, 0))
            for master in masters:
                row = {
                    "id": master.id,
                    "имя": master.name,
                    "специализации": ", ".join(sorted(master.specialties)),
                    "активен": "да" if master.active else "нет",
                }
                ws.append(self._row_values(ws, row))
            self._save(wb)

    @staticmethod
    def _row_values(ws, row: dict) -> list:
        """Пишет значения строго по фактическому порядку колонок листа.

        Раньше строка собиралась в порядке константы BOOKING_HEADERS. Если
        админ переставлял колонки в готовом bookings.xlsx, данные молча
        попадали не в те столбцы. Теперь сопоставляем по имени заголовка.
        """
        actual = [cell.value for cell in ws[1]]
        return [safe_cell(row.get(header, "")) if header else "" for header in actual]

    def _append(self, sheet_name: str, row: dict, headers: list[str]) -> None:
        with self._lock:
            wb = self._load()
            ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.create_sheet(sheet_name)
            self._ensure_headers(ws, headers)
            ws.append(self._row_values(ws, row))
            self._save(wb)

    def read_rows(self, sheet_name: str) -> list[dict]:
        with self._lock:
            wb = self._load()
            if sheet_name not in wb.sheetnames:
                return []
            ws = wb[sheet_name]
            headers = [cell.value for cell in ws[1]]
            rows = []
            for values in ws.iter_rows(min_row=2, values_only=True):
                if all(v is None or v == "" for v in values):
                    continue
                rows.append({str(headers[i]): values[i] for i in range(min(len(headers), len(values)))})
            return rows

    def busy_intervals(
        self,
        date_iso: str,
        master_id: str,
        exclude_booking_id: str | None = None,
    ) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        for row in self.read_rows("Записи"):
            if str(row.get("дата", "")) != date_iso:
                continue
            if str(row.get("мастер_id", "")) != master_id:
                continue
            if exclude_booking_id and str(row.get("booking_id", "")) == exclude_booking_id:
                continue
            status = str(row.get("статус", ""))
            if status not in ACTIVE_STATUSES:
                continue
            time_value = str(row.get("время_начала", ""))
            if not re.fullmatch(r"\d{2}:\d{2}", time_value):
                continue
            start = int(time_value[:2]) * 60 + int(time_value[3:])
            digits = re.findall(r"\d+", str(row.get("длительность_мин", "60")))
            duration = int(digits[0]) if digits else 60
            result.append((start, start + duration))
        return result

    def find_client_by_phone(self, phone: str | None) -> dict | None:
        normalized = _read_phone(phone)
        if not normalized:
            return None
        for sheet in ("Клиенты", "Записи"):
            for row in self.read_rows(sheet):
                if _read_phone(row.get("телефон")) == normalized:
                    return row
        return None

    def get_client_history(self, phone: str | None) -> dict:
        normalized = _read_phone(phone)
        empty = {
            "found": False, "name": "", "last_date": "", "last_service": "",
            "last_master": "", "visits": 0, "next_recommended": "",
            "preferred_master": "", "recommendation": "",
        }
        if not normalized:
            return empty
        rows = [
            row for row in self.read_rows("Записи")
            if _read_phone(row.get("телефон")) == normalized
        ]
        if not rows:
            client = self.find_client_by_phone(normalized)
            if not client:
                return empty
            return {
                **empty,
                "found": True,
                "name": str(client.get("имя", "")),
                "preferred_master": str(client.get("предпочтительный_мастер", "")),
                # В листе «Клиенты» нет колонки «следующая_дата» — не выдаём
                # текст рекомендации за дату повторного визита.
                "next_recommended": "",
                "recommendation": str(client.get("интервал_рекомендации", "")),
            }
        rows.sort(key=lambda r: (str(r.get("дата", "")), str(r.get("время_начала", ""))))
        last = rows[-1]
        last_date = str(last.get("дата", ""))
        # Интервал рекомендации хранится в справочнике клиентов.
        client = self.find_client_by_phone(normalized) or {}
        recommendation = str(client.get("интервал_рекомендации", ""))
        visits = len({str(r.get("visit_id") or r.get("booking_id") or index) for index, r in enumerate(rows)})
        next_recommended = str(last.get("следующая_дата", "") or "") or next_visit_date(last_date, recommendation) or ""
        return {
            "found": True,
            "name": str(last.get("имя", "")),
            "last_date": last_date,
            "last_service": str(last.get("услуга", "")),
            "last_master": str(last.get("мастер", "")),
            "visits": visits,
            "next_recommended": next_recommended,
            "preferred_master": str(client.get("предпочтительный_мастер", "")) or str(last.get("мастер", "")),
            "recommendation": recommendation,
        }

    def find_duplicate_booking(
        self,
        phone: str | None,
        date_iso: str,
        time_value: str,
        service_name: str,
    ) -> str:
        """Возвращает booking_id, если такая активная запись уже есть."""
        normalized = _read_phone(phone)
        if not normalized:
            return ""
        for row in self.read_rows("Записи"):
            if str(row.get("статус", "")) not in ACTIVE_STATUSES:
                continue
            if _read_phone(row.get("телефон")) != normalized:
                continue
            if str(row.get("дата", "")) != date_iso:
                continue
            if str(row.get("время_начала", "")) != time_value:
                continue
            if str(row.get("услуга", "")) != service_name:
                continue
            return str(row.get("booking_id", ""))
        return ""

    def get_booking(self, booking_id: str) -> dict | None:
        if not booking_id:
            return None
        for row in self.read_rows("Записи"):
            if str(row.get("booking_id", "")) == booking_id:
                return row
        return None

    def find_active_booking(self, phone: str | None) -> dict | None:
        """Ближайшая будущая активная запись по телефону.

        Нужна для отмены/переноса после перезапуска бота, когда сессия в памяти
        уже потеряна, а запись в Excel осталась.
        """
        normalized = _read_phone(phone)
        if not normalized:
            return None
        now = datetime.now(ZoneInfo(self.timezone))
        today = now.strftime("%Y-%m-%d")
        current_time = now.strftime("%H:%M")
        candidates: list[dict] = []
        for row in self.read_rows("Записи"):
            if str(row.get("статус", "")) not in ACTIVE_STATUSES:
                continue
            if _read_phone(row.get("телефон")) != normalized:
                continue
            row_date = str(row.get("дата", ""))
            row_time = str(row.get("время_начала", ""))
            if row_date < today or (row_date == today and row_time < current_time):
                continue
            candidates.append(row)
        if not candidates:
            return None
        candidates.sort(key=lambda r: (str(r.get("дата", "")), str(r.get("время_начала", ""))))
        return candidates[0]

    def mark_rescheduled(self, booking_id: str, peer_hash: str = "") -> bool:
        with self._lock:
            wb = self._load()
            if "Записи" not in wb.sheetnames:
                return False
            ws = wb["Записи"]
            headers = [cell.value for cell in ws[1]]
            if "booking_id" not in headers or "статус" not in headers:
                return False
            id_col = headers.index("booking_id") + 1
            status_col = headers.index("статус") + 1
            changed = False
            for row in range(2, ws.max_row + 1):
                if str(ws.cell(row, id_col).value) == booking_id:
                    ws.cell(row, status_col, "перенесена")
                    changed = True
            if changed:
                self._save(wb)
                self.append_log(peer_hash, "reschedule", booking_id, "ok")
            return changed

    def add_waitlist_booking(
        self,
        service: Service,
        date_iso: str,
        time_value: str,
        name: str,
        phone: str,
        wishes: str = "",
        peer_hash: str = "",
    ) -> str:
        """Создаёт заявку в листе ожидания (раньше метод был, но не вызывался)."""
        now = self._now()
        wait_id = "WL-" + datetime.now(ZoneInfo(self.timezone)).strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:4].upper()
        row = {
            "booking_id": wait_id,
            "visit_id": wait_id,
            "created_at": now,
            "channel": "чат-бот",
            "client_id": uuid.uuid5(uuid.NAMESPACE_URL, phone).hex[:12],
            "имя": name,
            "телефон": phone,
            "мастер_id": "",
            "категория": service.category,
            "услуга": service.name,
            "услуга_id": service.service_id,
            "мастер": "",
            "дата": date_iso,
            "время_начала": time_value,
            "длительность_мин": service.duration_min,
            "цена": service.price,
            "валюта": "₽",
            "статус": "лист ожидания",
            "пожелания": wishes,
            "напоминание": "нет",
            "следующая_дата": "",
            "статус_менеджера": "",
            "комментарий_менеджера": "",
            "желаемая_дата": date_iso,
            "желаемое_время": time_value,
            "дата_добавления": now,
            "уведомлён": "нет",
        }
        self.add_waitlist(row, peer_hash)
        return wait_id

    def commit_booking(
        self,
        service: Service,
        slot: Slot,
        name: str,
        phone: str,
        wishes: str = "",
        reminder: bool = False,
        peer_hash: str = "",
    ) -> str:
        now = self._now()
        duplicate = self.find_duplicate_booking(phone, slot.date, slot.time, service.name)
        if duplicate:
            # Повторное «да» или дубль события VK не должны создавать вторую строку.
            self.append_log(peer_hash, "booking_duplicate", f"{service.name} {slot.date} {slot.time}", duplicate)
            return duplicate
        booking_id = "LUM-" + datetime.now(ZoneInfo(self.timezone)).strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:4].upper()
        visit_id = booking_id
        next_date = next_visit_date(slot.date, service.recommendation)

        row = {
            "booking_id": booking_id,
            "visit_id": visit_id,
            "created_at": now,
            "channel": "чат-бот",
            "client_id": uuid.uuid5(uuid.NAMESPACE_URL, phone).hex[:12],
            "имя": name,
            "телефон": phone,
            "мастер_id": slot.master_id,
            "категория": service.category,
            "услуга": service.name,
            "услуга_id": service.service_id,
            "мастер": slot.master_name,
            "дата": slot.date,
            "время_начала": slot.time,
            "длительность_мин": service.duration_min,
            "цена": service.price,
            "валюта": "₽",
            "статус": "подтверждена",
            "пожелания": wishes,
            "напоминание": "да" if reminder else "нет",
            "следующая_дата": next_date,
            "статус_менеджера": "",
            "комментарий_менеджера": "",
        }
        self._append("Записи", row, BOOKING_HEADERS)
        self.upsert_client(row, service.recommendation, reminder)
        self.append_log(peer_hash, "booking_confirmed", f"{service.name} {slot.date} {slot.time}", booking_id)
        return booking_id

    def upsert_client(self, booking_row: dict, recommendation: str = "", reminder: bool = False) -> None:
        phone = str(booking_row.get("телефон", ""))
        normalized = _read_phone(phone)
        if not normalized:
            return
        with self._lock:
            wb = self._load()
            ws = wb["Клиенты"] if "Клиенты" in wb.sheetnames else wb.create_sheet("Клиенты")
            self._ensure_headers(ws, CLIENT_HEADERS)
            headers = [cell.value for cell in ws[1]]
            target_row = None
            for index, values in enumerate(ws.iter_rows(min_row=2), start=2):
                row_phone = _read_phone(values[headers.index("телефон")].value if "телефон" in headers else None)
                if row_phone == normalized:
                    target_row = index
                    break
            values = {
                "client_id": booking_row.get("client_id", ""),
                "имя": booking_row.get("имя", ""),
                "телефон": normalized,
                "первый_визит": booking_row.get("дата", ""),
                "последний_визит": booking_row.get("дата", ""),
                "последняя_услуга": booking_row.get("услуга", ""),
                "предпочтительный_мастер": booking_row.get("мастер", ""),
                "интервал_рекомендации": recommendation,
                "согласие_на_напоминание": "да" if reminder else "нет",
                "примечание": "",
            }
            if target_row is None:
                ws.append(self._row_values(ws, values))
            else:
                actual = [cell.value for cell in ws[1]]
                for col, header in enumerate(actual, 1):
                    if not header or header not in values:
                        continue
                    existing = ws.cell(target_row, col).value
                    if header in {"первый_визит", "примечание"} and existing:
                        continue
                    if header == "последний_визит" and existing and str(values[header]) < str(existing):
                        continue
                    ws.cell(target_row, col, safe_cell(values[header]))
            self._save(wb)

    def add_waitlist(self, payload: dict, peer_hash: str = "") -> None:
        row = dict(payload)
        row.setdefault("created_at", self._now())
        row.setdefault("статус", "лист ожидания")
        row.setdefault("желаемая_дата", payload.get("дата", ""))
        row.setdefault("желаемое_время", payload.get("время_начала", ""))
        row.setdefault("дата_добавления", self._now())
        row.setdefault("уведомлён", "нет")
        self._append("Лист ожидания", row, WAITLIST_HEADERS)
        self.append_log(peer_hash, "waitlist", "добавлен в лист ожидания", "ok")

    def mark_cancelled(self, booking_id: str, peer_hash: str = "") -> bool:
        with self._lock:
            wb = self._load()
            if "Записи" not in wb.sheetnames:
                return False
            ws = wb["Записи"]
            headers = [cell.value for cell in ws[1]]
            if "booking_id" not in headers or "статус" not in headers:
                return False
            id_col = headers.index("booking_id") + 1
            status_col = headers.index("статус") + 1
            changed = False
            for row in range(2, ws.max_row + 1):
                if str(ws.cell(row, id_col).value) == booking_id:
                    ws.cell(row, status_col, "отменена")
                    changed = True
            if changed:
                self._save(wb)
                self.append_log(peer_hash, "cancel", booking_id, "ok")
            return changed

    def anonymize_client(self, phone: str | None, peer_hash: str = "") -> bool:
        normalized = _read_phone(phone)
        if not normalized:
            return False
        changed = False
        with self._lock:
            wb = self._load()
            for sheet_name in ("Записи", "Клиенты", "Лист ожидания"):
                if sheet_name not in wb.sheetnames:
                    continue
                ws = wb[sheet_name]
                headers = [cell.value for cell in ws[1]]
                if "телефон" not in headers:
                    continue
                phone_col = headers.index("телефон") + 1
                name_col = headers.index("имя") + 1 if "имя" in headers else None
                wishes_col = headers.index("пожелания") + 1 if "пожелания" in headers else None
                for row in range(2, ws.max_row + 1):
                    if _read_phone(ws.cell(row, phone_col).value) == normalized:
                        ws.cell(row, phone_col, "УДАЛЕНО")
                        if name_col:
                            ws.cell(row, name_col, "УДАЛЕНО")
                        if wishes_col:
                            # Пожелания часто содержат имя/особенности клиента.
                            ws.cell(row, wishes_col, "УДАЛЕНО")
                        changed = True
            if changed:
                self._save(wb)
                self.append_log(peer_hash, "privacy_delete", "данные обезличены", "ok")
        return changed

    def append_log(
        self,
        peer_hash: str,
        intent: str,
        bot_answer: str,
        result: str,
        requires_manager: bool = False,
    ) -> None:
        # В лог попадает только хэш peer_id и короткий intent — без персональных данных.
        self._append("Лог", {
            "timestamp": self._now(),
            "peer_hash": peer_hash,
            "intent": intent[:120],
            "bot_answer": bot_answer[:300],
            "tool_called": "",
            "result": result[:120],
            "requires_manager": "да" if requires_manager else "нет",
        }, LOG_HEADERS)
