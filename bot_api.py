"""Минимальный асинхронный клиент Telegram Bot API (long polling)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from textutil import split_text

log = logging.getLogger("telegram")


class TelegramError(Exception):
    def __init__(self, code: int = 0, description: str = "", parameters: dict | None = None):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.parameters = parameters or {}


class TelegramClient:
    def __init__(self, token: str):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}/"
        self.session: aiohttp.ClientSession | None = None
        self.bot_id: int = 0
        self.username: str = ""

    def _sanitize(self, value: Any) -> str:
        return str(value).replace(self.token, "***")

    async def start(self) -> dict:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        me = await self.call("getMe")
        self.bot_id = int(me["id"])
        self.username = me.get("username", "")
        return me

    async def close(self) -> None:
        if self.session is not None and not self.session.closed:
            await self.session.close()

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 60,
        retries: int = 4,
    ) -> Any:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        assert self.session is not None
        url = self.base + method
        params = params or {}
        last_desc = ""
        for attempt in range(1, retries + 1):
            try:
                async with self.session.post(
                    url, json=params, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        raw = await resp.text()
                        data = {"ok": False, "error_code": resp.status, "description": raw[:300]}
                    if data.get("ok"):
                        return data.get("result")
                    code = int(data.get("error_code", resp.status) or resp.status)
                    desc = str(data.get("description", ""))
                    parameters = data.get("parameters") or {}
                    last_desc = f"{code}: {desc}"
                    if code == 429:
                        wait = int(parameters.get("retry_after", 3) or 3) + 1
                        log.warning("Telegram 429 on %s: retry_after=%s", method, wait)
                        await asyncio.sleep(wait)
                        continue
                    if code >= 500:
                        log.warning("Telegram %s on %s (attempt %s)", code, method, attempt)
                        await asyncio.sleep(1.2 * attempt)
                        continue
                    raise TelegramError(code, self._sanitize(desc), parameters)
            except TelegramError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_desc = f"{type(exc).__name__}: {self._sanitize(exc)}"[:200]
                log.warning("Telegram network error on %s (attempt %s): %s", method, attempt, last_desc)
                await asyncio.sleep(1.2 * attempt)
        raise TelegramError(0, f"{method} failed after {retries} attempts: {last_desc}")

    async def get_updates(
        self,
        offset: int | None,
        poll_timeout: int = 30,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        params: dict[str, Any] = {"timeout": poll_timeout}
        if offset is not None:
            params["offset"] = offset
        if allowed_updates:
            params["allowed_updates"] = allowed_updates
        result = await self.call("getUpdates", params, timeout=poll_timeout + 15, retries=2)
        return result or []

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        disable_notification: bool = False,
    ) -> dict:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to_message_id is not None:
            params["reply_to_message_id"] = reply_to_message_id
            params["allow_sending_without_reply"] = True
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        if disable_notification:
            params["disable_notification"] = True
        return await self.call("sendMessage", params)

    async def send_long_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        disable_notification: bool = False,
    ) -> list[int]:
        chunks = split_text(text, 4000)
        ids: list[int] = []
        for i, chunk in enumerate(chunks):
            result = await self.send_message(
                chat_id,
                chunk,
                reply_to_message_id=reply_to_message_id if i == 0 else None,
                reply_markup=reply_markup if i == len(chunks) - 1 else None,
                disable_notification=disable_notification,
            )
            if isinstance(result, dict) and "message_id" in result:
                ids.append(int(result["message_id"]))
        return ids

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict | None
    ) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        try:
            await self.call("editMessageReplyMarkup", params)
        except TelegramError as exc:
            if "message is not modified" in exc.description.lower():
                return
            raise

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text[:200]
        try:
            await self.call("answerCallbackQuery", params)
        except TelegramError as exc:
            log.warning("answerCallbackQuery failed: %s", exc)

    async def get_chat(self, chat_id: int | str) -> dict:
        return await self.call("getChat", {"chat_id": chat_id})

    async def get_chat_member(self, chat_id: int | str, user_id: int) -> dict:
        return await self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    async def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        try:
            await self.call("sendChatAction", {"chat_id": chat_id, "action": action})
        except TelegramError:
            pass
