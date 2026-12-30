"""Асинхронный клиент Gemini REST API с ретраями и резервной моделью."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp

from config import GEMINI_API_KEY, GEMINI_MODELS, LLM_TIMEOUT_SECONDS
from textutil import parse_json_loose

log = logging.getLogger("llm")

API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"


class LLMError(Exception):
    pass


class _HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body[:1000]


class GeminiClient:
    def __init__(
        self,
        db,
        api_key: str = GEMINI_API_KEY,
        models: list[str] | None = None,
        timeout: int = LLM_TIMEOUT_SECONDS,
    ):
        self.db = db
        self.api_key = api_key
        self.models = list(models or GEMINI_MODELS)
        self.timeout = timeout
        self.session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()

    async def close(self) -> None:
        if self.session is not None and not self.session.closed:
            await self.session.close()

    async def _request(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        await self.start()
        assert self.session is not None
        url = f"{API_ROOT}/{model}:generateContent"
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with self.session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
            raw = await resp.text()
            if resp.status != 200:
                raise _HttpError(resp.status, raw)
            try:
                return json.loads(raw)
            except Exception as exc:
                raise LLMError(f"bad JSON from Gemini: {exc}") from exc

    def _build_payload(
        self,
        *,
        system: str,
        user: str,
        json_mode: bool,
        temperature: float,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if json_mode:
            config["responseMimeType"] = "application/json"
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        return payload

    async def generate(
        self,
        *,
        system: str,
        user: str,
        json_mode: bool = False,
        temperature: float = 0.9,
        max_output_tokens: int = 2048,
        task: str = "llm",
    ) -> str:
        """Возвращает текст ответа Gemini. Пробует модели по очереди, каждую до 2 раз."""
        payload = self._build_payload(
            system=system,
            user=user,
            json_mode=json_mode,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        last_err: Exception | None = None
        for model in self.models:
            for attempt in range(1, 3):
                try:
                    data = await self._request(model, payload)
                    usage = data.get("usageMetadata") or {}
                    candidates = data.get("candidates") or []
                    if not candidates:
                        block = (data.get("promptFeedback") or {}).get("blockReason")
                        raise LLMError(f"no candidates (blockReason={block})")
                    cand = candidates[0]
                    parts = (cand.get("content") or {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    finish = cand.get("finishReason")
                    if not text.strip():
                        raise LLMError(f"empty response (finishReason={finish})")
                    self.db.log_llm_usage(
                        task=task,
                        model=model,
                        prompt_tokens=int(usage.get("promptTokenCount", 0) or 0),
                        output_tokens=int(usage.get("candidatesTokenCount", 0) or 0),
                        thoughts_tokens=int(usage.get("thoughtsTokenCount", 0) or 0),
                        total_tokens=int(usage.get("totalTokenCount", 0) or 0),
                        ok=1,
                    )
                    log.info(
                        "LLM ok task=%s model=%s finish=%s tokens=%s",
                        task, model, finish, usage.get("totalTokenCount"),
                    )
                    return text
                except _HttpError as exc:
                    last_err = exc
                    self.db.log_llm_usage(
                        task=task, model=model, ok=0, error=f"HTTP {exc.status}: {exc.body[:300]}"
                    )
                    log.warning(
                        "LLM HTTP %s task=%s model=%s attempt=%s: %s",
                        exc.status, task, model, attempt, exc.body[:200].replace("\n", " "),
                    )
                    if exc.status in (400, 401, 403, 404):
                        break  # смысла повторять ту же модель нет
                    await asyncio.sleep(1.5 * attempt)
                except (aiohttp.ClientError, asyncio.TimeoutError, LLMError) as exc:
                    last_err = exc
                    self.db.log_llm_usage(task=task, model=model, ok=0, error=f"{type(exc).__name__}: {exc}")
                    log.warning(
                        "LLM error task=%s model=%s attempt=%s: %s: %s",
                        task, model, attempt, type(exc).__name__, str(exc)[:200],
                    )
                    await asyncio.sleep(1.5 * attempt)
        raise LLMError(f"all models failed: {last_err}")

    async def generate_json(
        self,
        *,
        system: str,
        user: str,
        task: str = "llm",
        temperature: float = 0.9,
        max_output_tokens: int = 2048,
        parse_retries: int = 2,
    ) -> dict[str, Any]:
        """Запрашивает ответ в JSON и парсит его (с повтором при невалидном JSON)."""
        last_err: Exception | None = None
        prompt = user
        for attempt in range(1, parse_retries + 1):
            text = await self.generate(
                system=system,
                user=prompt,
                json_mode=True,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                task=task,
            )
            try:
                obj = parse_json_loose(text)
                if not isinstance(obj, dict):
                    raise ValueError("JSON is not an object")
                return obj
            except Exception as exc:
                last_err = exc
                log.warning("LLM JSON parse error task=%s attempt=%s: %s; text=%r", task, attempt, exc, text[:200])
                prompt = (
                    user
                    + "\n\nВАЖНО: предыдущий ответ не удалось разобрать как JSON. "
                    "Верни ТОЛЬКО корректный JSON-объект, без пояснений и без Markdown."
                )
        raise LLMError(f"invalid JSON after {parse_retries} attempts: {last_err}")
