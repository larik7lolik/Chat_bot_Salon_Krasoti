"""Минимальный безопасный клиент GigaChat API (OAuth + chat/completions)."""
from __future__ import annotations

import base64
import logging
import time
import uuid
from typing import Any

import requests

from config import Config

log = logging.getLogger(__name__)


class GigaChatError(RuntimeError):
    pass


class GigaChatClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        self._model_override: str | None = None

    @property
    def _verify(self):
        """Путь к CA-bundle или bool. Проверка TLS остаётся включённой."""
        if self.config.gigachat_ca_bundle:
            return str(self.config.gigachat_ca_bundle)
        return self.config.gigachat_verify_ssl

    def _basic_auth(self) -> str:
        if self.config.gigachat_auth_key:
            # По документации Authorization Key уже готов к подставке после `Basic`.
            return self.config.gigachat_auth_key
        if self.config.gigachat_client_id and self.config.gigachat_client_secret:
            raw = f"{self.config.gigachat_client_id}:{self.config.gigachat_client_secret}"
            return base64.b64encode(raw.encode("utf-8")).decode("ascii")
        raise GigaChatError("Не задан ни Authorization Key, ни Client ID + Client Secret")

    def _fetch_token(self) -> None:
        # Редкий сброс TCP на OAuth не должен ронять весь ответ Ирины.
        response: requests.Response | None = None
        last_error: requests.RequestException | None = None
        for attempt in range(3):
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "RqUID": str(uuid.uuid4()),
                "Authorization": f"Basic {self._basic_auth()}",
            }
            try:
                response = self._session.post(
                    self.config.gigachat_oauth_url,
                    headers=headers,
                    data={"scope": self.config.gigachat_scope},
                    timeout=self.config.gigachat_timeout,
                    verify=self._verify,
                )
                break
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    log.warning("Ошибка сети при получении токена GigaChat, повтор")
                    time.sleep(1)
        if response is None:
            raise GigaChatError("Ошибка сети при получении токена GigaChat") from last_error

        if response.status_code >= 400:
            # Не логируем тело ответа: оно может содержать чувствительные данные.
            raise GigaChatError(f"OAuth GigaChat вернул HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise GigaChatError("Некорректный JSON от OAuth GigaChat") from exc

        token = payload.get("access_token")
        if not token:
            raise GigaChatError("В ответе OAuth нет access_token")
        expires_ms = payload.get("expires_at")
        if isinstance(expires_ms, (int, float)):
            self._expires_at = expires_ms / 1000.0 - 60
        else:
            self._expires_at = time.time() + 1700
        self._token = token
        log.info("Получен новый access token GigaChat (срок действия обновлён)")

    @property
    def token(self) -> str:
        if not self._token or time.time() >= self._expires_at:
            self._fetch_token()
        assert self._token is not None
        return self._token

    def _available_chat_models(self) -> list[str]:
        try:
            response = self._session.get(
                f"{self.config.gigachat_api_base}/models",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.config.gigachat_timeout,
                verify=self._verify,
            )
            if response.status_code >= 400:
                return []
            data = response.json()
            models = [str(item.get("id", "")) for item in data.get("data", []) if isinstance(item, dict)]
        except (requests.RequestException, ValueError):
            return []
        return [
            model for model in models
            if model and "embedding" not in model.lower() and not model.lower().startswith("embeddings")
        ]

    def _pick_model(self, failed_model: str) -> str | None:
        models = self._available_chat_models()
        if not models:
            return None
        preferred = "GigaChat-2" if failed_model.startswith("GigaChat-2") else models[0]
        if preferred not in models:
            preferred = models[0]
        if preferred == failed_model:
            return None
        self._model_override = preferred
        log.warning("Модель %s недоступна, переключился на %s", failed_model, preferred)
        return preferred

    def chat(self, messages: list[dict[str, str]], max_retries: int = 2) -> str:
        payload: dict[str, Any] = {
            "messages": messages,
            "stream": False,
            "repetition_penalty": 1,
            # Ниже температура — меньше «творчества» в датах, ценах и слотах.
            "temperature": 0.3,
        }
        url = f"{self.config.gigachat_api_base}/chat/completions"
        for attempt in range(max_retries + 1):
            model = self._model_override or self.config.gigachat_model
            payload["model"] = model
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            }
            try:
                response = self._session.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=self.config.gigachat_timeout,
                    verify=self._verify,
                )
            except requests.RequestException as exc:
                raise GigaChatError("Ошибка сети при запросе к GigaChat") from exc

            if response.status_code == 401 and attempt < max_retries:
                self._token = None
                self._expires_at = 0.0
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < max_retries:
                log.warning("GigaChat временно недоступен (HTTP %s), повтор", response.status_code)
                time.sleep(1 + attempt)
                continue
            if response.status_code == 404 and "No such model" in response.text[:300]:
                replacement = self._pick_model(model)
                if replacement and attempt < max_retries:
                    continue
            if response.status_code >= 400:
                raise GigaChatError(f"GigaChat вернул HTTP {response.status_code}")
            try:
                data = response.json()
                content = data["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError) as exc:
                raise GigaChatError("Некорректный ответ GigaChat") from exc
            return str(content).strip()
        raise GigaChatError("Не удалось авторизоваться в GigaChat")
