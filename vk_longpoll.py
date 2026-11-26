"""Клиент Bots Long Poll API ВКонтакте на чистом requests."""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable

import requests

from config import Config
from security import hash_peer

log = logging.getLogger(__name__)


class VKError(RuntimeError):
    pass


class TypingIndicator:
    """Живой индикатор «Ирина печатает…» в VK, пока готовится ответ.

    VK показывает статус 5–10 секунд или до отправки сообщения, поэтому
    во время долгого запроса к GigaChat статус обновляется каждые 4 секунды.
    """

    def __init__(self, vk: "VKLongPoll", peer_id: int, config: Config) -> None:
        self.vk = vk
        self.peer_id = peer_id
        self.enabled = config.typing_enabled
        self.min_sec = config.typing_min_sec
        self.refresh_sec = config.typing_refresh_sec
        self._stop = threading.Event()
        self._started_at = 0.0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._started_at = time.monotonic()
        if self.vk.set_activity(self.peer_id):
            # В лог пишем только хэш: peer_id — персональные данные.
            log.info("Индикатор «печатает» показан peer=%s", hash_peer(self.peer_id))
        self._thread = threading.Thread(
            target=self._loop,
            name=f"typing-{self.peer_id}",
            daemon=True,
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.refresh_sec):
            self.vk.set_activity(self.peer_id)

    def stop(self) -> None:
        """Гасит индикатор, выдерживая минимальную видимую паузу."""
        if self._thread is None:
            return
        remaining = self.min_sec - (time.monotonic() - self._started_at)
        if remaining > 0:
            self._stop.wait(remaining)
        self._stop.set()
        self._thread.join(timeout=1)
        self._thread = None


class VKLongPoll:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        # Индикатор набора текста работает в отдельном потоке — своя сессия,
        # чтобы не мешать Long Poll и не гоняться за общим socket.
        self._activity_session = requests.Session()
        self._activity_session.headers.update({"Accept": "application/json"})
        self._notify_session = requests.Session()
        self._notify_session.headers.update({"Accept": "application/json"})
        self._server = ""
        self._key = ""
        self._ts = ""
        self._running = False
        # VK может повторно отдать событие при откате ts. Без дедупликации
        # это превращается в двойную запись клиента.
        self._seen_order: deque[int] = deque()
        self._seen: set[int] = set()
        # Одна запись = одно уведомление, даже если событие пришло дважды.
        self._notified_bookings: set[str] = set()
        self._notify_lock = threading.Lock()

    def _api(
        self,
        method: str,
        params: dict,
        session: requests.Session | None = None,
        timeout: int | None = None,
    ) -> dict:
        payload = {
            "access_token": self.config.vk_access_token,
            "v": self.config.vk_api_version,
            **params,
        }
        try:
            response = (session or self._session).post(
                f"{self.config.vk_api_base}/{method}",
                data=payload,
                timeout=timeout or self.config.gigachat_timeout,
            )
        except requests.RequestException as exc:
            raise VKError(f"Ошибка сети при вызове {method}") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise VKError(f"Некорректный JSON от {method}") from exc
        if "error" in data:
            code = data["error"].get("error_code", "unknown")
            # Не логируем access_token и текст ошибки целиком.
            raise VKError(f"VK API {method}: error_code={code}")
        return data.get("response", {})

    def _get_server(self) -> None:
        response = self._api("groups.getLongPollServer", {"group_id": abs(int(self.config.vk_group_id))})
        self._server = str(response["server"])
        self._key = str(response["key"])
        self._ts = str(response["ts"])
        log.info("Long Poll сервер получен")

    def set_activity(self, peer_id: int, activity_type: str = "typing") -> bool:
        """Показывает «Ирина печатает…». Сбой API не должен ломать ответ."""
        try:
            self._api(
                "messages.setActivity",
                {"peer_id": peer_id, "type": activity_type},
                session=self._activity_session,
                timeout=5,
            )
            return True
        except VKError:
            log.debug("Не удалось показать индикатор набора текста")
            return False

    @staticmethod
    def _booking_notification(info: dict[str, str]) -> str:
        head = "Перенос записи" if info.get("type") == "перенос" else "Новая запись"
        lines = [
            f"{head} в Lumi Beauty Studio ✨",
            f"Номер: {info.get('booking_id', '—')}",
            f"Клиент: {info.get('client', '—')} | {info.get('phone', '—')}",
            f"Услуга: {info.get('service', '—')}, {info.get('duration', '—')}, {info.get('price', '—')}",
            f"Когда: {info.get('when', '—')}",
            f"Мастер: {info.get('master', '—')}",
        ]
        wishes = (info.get("wishes") or "").strip()
        if wishes and wishes != "-":
            lines.append(f"Пожелания: {wishes}")
        if info.get("client_link"):
            lines.append(f"Написал(а) в VK: {info['client_link']}")
        return "\n".join(lines)

    def notify_booking(self, info: dict[str, str]) -> None:
        """Отправляет administrators личное сообщение о новой записи."""
        if not self.config.booking_notify_enabled or not self.config.vk_admin_ids:
            return
        booking_id = (info.get("booking_id") or "").strip()
        with self._notify_lock:
            if booking_id and booking_id in self._notified_bookings:
                return
            if booking_id:
                self._notified_bookings.add(booking_id)
        text = self._booking_notification(info)
        threading.Thread(
            target=self._send_booking_notification,
            args=(text,),
            daemon=True,
            name="booking-notify",
        ).start()

    def _send_booking_notification(self, text: str) -> None:
        for admin_id in self.config.vk_admin_ids:
            try:
                self._api(
                    "messages.send",
                    {
                        "peer_id": admin_id,
                        "message": text,
                        "random_id": secrets.randbelow(2**31),
                    },
                    session=self._notify_session,
                    timeout=10,
                )
            except VKError:
                # Не логируем текст: там телефон и имя клиента.
                log.warning("Не удалось отправить уведомление администратору ВКонтакте")

    @staticmethod
    def _chunks(text: str, limit: int = 4000) -> list[str]:
        """Делит длинный ответ по строкам, чтобы не рвать слово на 4096."""
        chunks: list[str] = []
        current = ""
        for line in text.split("\n"):
            while len(line) > limit:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(line[:limit])
                line = line[limit:]
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > limit and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current.strip():
            chunks.append(current)
        return chunks or [text[:limit]]

    def send_message(self, peer_id: int, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        for chunk in self._chunks(text):
            self._api("messages.send", {
                "peer_id": peer_id,
                "message": chunk,
                "random_id": secrets.randbelow(2**31),
            })
        return True

    def _is_admin_chat(self, from_id: int) -> bool:
        """Администратор не должен получать переписку как клиент."""
        return not self.config.vk_admin_chat_enabled and from_id in self.config.vk_admin_ids

    def _is_duplicate(self, message_id: object) -> bool:
        try:
            key = int(message_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        if key in self._seen:
            return True
        if len(self._seen_order) >= 1000:
            self._seen.discard(self._seen_order.popleft())
        self._seen_order.append(key)
        self._seen.add(key)
        return False

    @staticmethod
    def _extract_text(message: dict) -> str:
        """Текст сообщения или подпись кнопки клавиатуры (payload)."""
        text = str(message.get("text", "") or "")
        if text.strip():
            return text
        payload = message.get("payload")
        if not payload:
            return ""
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
        except (ValueError, TypeError):
            return ""
        if isinstance(data, dict):
            for key in ("text", "message", "command"):
                if data.get(key):
                    return str(data[key])
        return ""

    def _addressed(self, peer_id: int, text: str) -> bool:
        """В беседе отвечаем только когда бота позвали или упомянули."""
        if peer_id < 2_000_000_000:
            return True
        lower = text.lower()
        group = str(abs(int(self.config.vk_group_id)))
        return f"[club{group}|" in lower or "бот" in lower or "ирина" in lower

    def run(self, handler: Callable[[int, str], str]) -> None:
        """Бесконечный цикл Long Poll. handler(peer_id, text) -> ответ."""
        backoff = 1
        self._running = True
        while self._running and not self._server:
            try:
                self._get_server()
                backoff = 1
            except VKError:
                log.warning("Не удалось получить Long Poll сервер, повтор через %s c", backoff)
                time.sleep(min(backoff, 30))
                backoff = min(backoff * 2, 30)
        while self._running:
            try:
                response = self._session.get(
                    self._server,
                    params={
                        "act": "a_check",
                        "key": self._key,
                        "ts": self._ts,
                        "wait": self.config.vk_longpoll_wait,
                    },
                    timeout=self.config.vk_longpoll_wait + 10,
                )
                data = response.json()
            except (requests.RequestException, ValueError):
                log.warning("Long Poll недоступен, повтор через %s c", backoff)
                time.sleep(min(backoff, 30))
                backoff = min(backoff * 2, 30)
                continue

            failed = data.get("failed")
            if failed == 1:
                self._ts = str(data.get("ts", self._ts))
                backoff = 1
                continue
            if failed in (2, 3):
                log.warning("Long Poll ключ устарел, обновляем сессию")
                try:
                    self._get_server()
                    backoff = 1
                except VKError:
                    log.warning("Не удалось обновить Long Poll сессию, повтор через %s c", backoff)
                    time.sleep(min(backoff, 30))
                    backoff = min(backoff * 2, 30)
                continue
            if failed:
                time.sleep(min(backoff, 30))
                backoff = min(backoff * 2, 30)
                continue

            backoff = 1
            self._ts = str(data.get("ts", self._ts))
            for event in data.get("updates", []):
                if event.get("type") != "message_new":
                    continue
                obj = event.get("object", {})
                message = obj.get("message", obj)
                from_id = int(message.get("from_id", 0))
                if from_id <= 0:
                    continue
                if message.get("out") in (1, True):
                    continue
                # Личные сообщения администратора — только заявки. Чтобы не
                # дублировать диалог, его сообщения не запускают ответ бота.
                if self._is_admin_chat(from_id):
                    continue
                if self._is_duplicate(message.get("id") or message.get("conversation_message_id")):
                    continue
                peer_id = int(message.get("peer_id", from_id))
                text = self._extract_text(message)
                if not text.strip():
                    continue
                if not self._addressed(peer_id, text):
                    continue
                typing = TypingIndicator(self, peer_id, self.config)
                typing.start()
                try:
                    answer = handler(peer_id, text)
                except Exception:
                    # Не падаем весь бот из-за одного сообщения.
                    log.exception("Ошибка обработки сообщения")
                    answer = "Небольшая техническая пауза, уточню и вернусь 🙂"
                finally:
                    typing.stop()
                if not answer:
                    continue
                try:
                    self.send_message(peer_id, answer)
                except VKError:
                    # Ошибка отправки не должна убивать Long Poll.
                    log.warning("Не удалось отправить ответ ВКонтакте")

    def stop(self) -> None:
        self._running = False
