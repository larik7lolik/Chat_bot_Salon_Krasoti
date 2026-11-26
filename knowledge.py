"""Загрузка базы знаний из XLSX и компактная выборка контекста для модели."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Волосы": (
        "волос", "стриж", "уклад", "окрашив", "мелиров", "тониров",
        "ботокс", "цвет", "блонд", "шатен",
    ),
    "Ногти": (
        "ногт", "маникюр", "педикюр", "покрыт", "дизайн", "укреплен",
        "spa", "гель", "лак", "кутикул",
    ),
    "Лицо": (
        "лиц", "пилинг", "чистк", "увлажнен", "антистресс", "массаж",
        "кож", "уход", "-black", "чёрн",
    ),
    "Брови": ("бров", "коррекц", "форма бровей", "ламинирован бров"),
    "Ресницы": ("ресниц", "ламинирован ресниц", "окрашиван ресниц", "восстановлен"),
}

FAQ_BOOST = ("запис", "отмен", "опозд", "гарант", "оплат", "карт", "ребен",
             "дет", "wi-fi", "вайфай", "сертификат", "скидк", "лояльн", "выходн",
             "беремен", "подготов", "уход", "срок", "держ", "ремонт")


@dataclass(frozen=True)
class Service:
    service_id: str
    category: str
    name: str
    description: str
    duration_min: int
    price: int
    recommendation: str


@dataclass(frozen=True)
class FaqItem:
    question: str
    answer: str


def _rows(path: Path, sheet_name: str) -> list[list[str]]:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in wb.sheetnames:
            return []
        ws = wb[sheet_name]
        return [
            ["" if cell is None else str(cell) for cell in row]
            for row in ws.iter_rows(values_only=True)
        ]
    finally:
        wb.close()


def _minutes(raw: str) -> int:
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else 60


def _money(raw: str) -> int:
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else 0


class KnowledgeBase:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.services: list[Service] = []
        self.faq: list[FaqItem] = []
        self.company: dict[str, str] = {}
        self.team_roles: list[str] = []
        self._load()

    def _load(self) -> None:
        for row in _rows(self.path, "Услуги")[1:]:
            if len(row) < 6 or not row[1].strip():
                continue
            self.services.append(
                Service(
                    service_id=f"row{len(self.services) + 1}",
                    category=row[0].strip(),
                    name=row[1].strip(),
                    description=row[2].strip(),
                    duration_min=_minutes(row[3]),
                    price=_money(row[4]),
                    recommendation=row[5].strip(),
                )
            )
        for row in _rows(self.path, "FAQ")[1:]:
            if len(row) >= 2 and row[0].strip():
                self.faq.append(FaqItem(row[0].strip(), row[1].strip()))
        for row in _rows(self.path, "О компании")[1:]:
            if len(row) >= 2 and row[0].strip():
                self.company[row[0].strip()] = row[1].strip()
        for row in _rows(self.path, "Команда")[1:]:
            if row and row[0].strip():
                role = row[0].strip().split(" #")[0]
                if role not in self.team_roles:
                    self.team_roles.append(role)

    @property
    def prices(self) -> set[str]:
        return {str(service.price) for service in self.services}

    def by_id(self, service_id: str) -> Service | None:
        for service in self.services:
            if service.service_id == service_id:
                return service
        return None

    def detect_categories(self, text: str) -> list[str]:
        lower = (text or "").lower()
        scored = []
        for category, keywords in CATEGORY_KEYWORDS.items():
            score = sum(1 for word in keywords if word in lower)
            if score:
                scored.append((score, category))
        scored.sort(reverse=True)
        return [category for _, category in scored]

    def _format_service(self, service: Service) -> str:
        return (
            f"- id={service.service_id} | {service.category} | {service.name} | "
            f"{service.duration_min} мин | {service.price} ₽ | {service.recommendation}"
        )

    def relevant_faq(self, text: str, limit: int = 4) -> list[FaqItem]:
        lower = (text or "").lower()
        words = {w for w in lower.split() if len(w) >= 4}
        scored = []
        for item in self.faq:
            haystack = (item.question + " " + item.answer).lower()
            score = sum(1 for w in words if w in haystack)
            if any(boost in lower for boost in FAQ_BOOST) and any(
                boost in haystack for boost in FAQ_BOOST
            ):
                score += 1
            if score:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:limit]]

    def catalog_for(
        self,
        text: str,
        category: str = "",
        service: Service | None = None,
        limit: int = 6,
    ) -> list[Service]:
        """Подбирает услуги, которые реально показываем модели.

        Если клиент уже выбрал услугу — она идёт первой, рядом 2–4 соседние из
        той же категории. Если названа только категория — показываем её услуги,
        чтобы Ирина предложила 2–3 варианта, а не угадывала номер за клиента.
        """
        chosen: list[Service] = []
        if service is not None:
            chosen.append(service)
        target_category = category or (service.category if service else "")
        if target_category:
            lower = (text or "").lower()
            matched: list[Service] = []
            others: list[Service] = []
            for item in self.services:
                if item.category != target_category or item in chosen:
                    continue
                head = item.name.split()[0].lower().replace("spa-", "")
                # «маникюр» важнее остальных услуг категории «Ногти».
                if len(head) >= 4 and head in lower:
                    matched.append(item)
                else:
                    others.append(item)
            chosen.extend(matched)
            chosen.extend(others)
        if not chosen:
            for detected in self.detect_categories(text):
                for item in self.services:
                    if item.category == detected and item not in chosen:
                        chosen.append(item)
        if not chosen:
            # Тема не определена: по паре услуг из каждой категории для ориентира.
            for detected in CATEGORY_KEYWORDS:
                chosen.extend([s for s in self.services if s.category == detected][:2])
        return chosen[:limit]

    def context_for(
        self,
        text: str,
        max_services: int = 10,
        services: list[Service] | None = None,
    ) -> str:
        if services is not None:
            chosen = services[:max_services]
        else:
            chosen = self.catalog_for(text, limit=max_services)

        lines = ["КАТАЛОГ УСЛУГ (только отсюда бери цены, длительность и названия):"]
        lines.extend(self._format_service(service) for service in chosen)
        if not chosen:
            lines.append("- Каталог временно недоступен.")

        faq = self.relevant_faq(text)
        if faq:
            lines.append("")
            lines.append("РЕЛЕВАНТНЫЕ ОТВЕТЫ ИЗ FAQ:")
            lines.extend(f"- В: {item.question}\n  О: {item.answer}" for item in faq)

        lines.append("")
        lines.append("РОЛИ КОМАНДЫ ИЗ БАЗЫ:")
        lines.append("- " + ", ".join(self.team_roles) if self.team_roles else "- не указаны")
        return "\n".join(lines)
