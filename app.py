"""Точка входа: long polling Telegram, обработчики, планировщик и память."""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import random
import re
import signal
import socket
import sys

from bot_api import TelegramClient, TelegramError
from config import (
    AMBIENT_EVAL_PROB,
    BOT_TOKEN,
    BOT_USERNAME_FALLBACK,
    CHANNEL_ID,
    CHANNEL_TITLE_FALLBACK,
    CHANNEL_USERNAME_FALLBACK,
    DB_PATH,
    DISCUSSION_CHAT_ID,
    GEMINI_API_KEY,
    LOG_DIR,
    PROMPT_PATH,
    MAX_REPLIES_PER_HOUR,
    MAX_SLOT_ATTEMPTS,
    MESSAGE_MAX_AGE_SECONDS,
    OWNER_ID,
    OWNER_USERNAME,
    PERSONA_ALIASES,
    REPLY_COOLDOWN_SECONDS,
    SINGLE_INSTANCE_PORT,
    SLOT_NAMES,
    WAKE_MINUTE,
    fmt_local,
    local_date_str,
    local_dt,
    local_hm,
    now_ts,
    weekday_ru,
    window_label,
)
from db import Database, seed_primary_chats
from devcontact import handle_egh_command, parse_egh_command
from llm import GeminiClient
from memory import summarize_chat_if_needed
from meow import handle_user_private
from owner import _current_slot, chats_markup, handle_callback, handle_private, single_toggle_markup, startup_info_text
from persona import (
    append_diary,
    decide_reply,
    ensure_day_plan,
    ensure_persona_prompt,
    generate_post,
    get_state,
    is_sleeping,
    save_state,
    sleep_info,
)
from textutil import split_text, truncate

log = logging.getLogger("app")

ALLOWED_UPDATES = ["message", "channel_post", "my_chat_member", "callback_query"]

# Служебный аккаунт Telegram, от имени которого приходят сообщения анонимных админов
# (и владельца, если у него в группе включено «Remain Anonymous»). Такие сообщения —
# это реплики живого человека, а не бота, поэтому их обрабатываем как обычные.
ANONYMOUS_ADMIN_ID = 1087968824


class BotApp:
    def __init__(self) -> None:
        self.db = Database()
        self.tg = TelegramClient(BOT_TOKEN)
        self.llm = GeminiClient(self.db)
        self.channel_id = CHANNEL_ID
        self.discussion_id = DISCUSSION_CHAT_ID
        self.owner_id = OWNER_ID
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._summary_locks: dict[int, asyncio.Lock] = {}
        self._dm_locks: dict[int, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._stop = asyncio.Event()
        self._offset: int | None = None
        self._started = False

    # ------------------------------------------------------------------ служебное
    def is_paused(self) -> bool:
        return (self.db.get_kv("paused", "1") or "1") == "1"

    def set_paused(self, paused: bool) -> None:
        self.db.set_kv("paused", "1" if paused else "0")

    def is_creator_message(self, msg: dict, chat_id: int | None = None) -> bool:
        """Сообщение от создателя (Egerhd): по OWNER_ID, по username OWNER_USERNAME.

        В «Чат Miniko» создатель пишет как анонимный админ (GroupAnonymousBot) — там такие
        сообщения тоже считаем сообщениями создателя. В остальных группах анонимный админ
        создателем не считается.
        """
        sender = msg.get("from") or {}
        uid = int(sender.get("id") or 0)
        if uid and self.owner_id and uid == int(self.owner_id):
            return True
        username = (sender.get("username") or "").strip().lstrip("@").lower()
        if username and OWNER_USERNAME and username == OWNER_USERNAME.lower():
            return True
        if uid == ANONYMOUS_ADMIN_ID and chat_id is not None and int(chat_id) == int(self.discussion_id):
            return True
        return False

    def _spawn(self, coro) -> None:
        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Фоновая задача завершилась с ошибкой")

        task = asyncio.create_task(runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self) -> None:
        ensure_persona_prompt()
        log.info("Пути: база %s; промпт %s; логи %s", DB_PATH, PROMPT_PATH, LOG_DIR)
        me = await self.tg.start()
        log.info("Telegram: @%s (id %s), can_read_all_group_messages=%s", me.get("username"), me.get("id"), me.get("can_read_all_group_messages"))
        await self.llm.start()

        channel_title = CHANNEL_TITLE_FALLBACK
        channel_username = CHANNEL_USERNAME_FALLBACK
        discussion_title = None
        try:
            ch = await self.tg.get_chat(self.channel_id)
            channel_title = ch.get("title") or channel_title
            channel_username = ch.get("username") or channel_username
            linked = ch.get("linked_chat_id")
            if linked:
                self.discussion_id = int(linked)
                try:
                    dch = await self.tg.get_chat(self.discussion_id)
                    discussion_title = dch.get("title")
                except TelegramError as exc:
                    log.warning("Не удалось получить данные группы обсуждений %s: %s", self.discussion_id, exc)
        except TelegramError as exc:
            log.warning("Не удалось получить данные канала %s: %s", self.channel_id, exc)

        seed_primary_chats(
            self.db,
            channel_title=channel_title,
            channel_username=channel_username,
            discussion_id=self.discussion_id,
            discussion_title=discussion_title,
        )
        self._started = True
        as_of = now_ts()
        asleep, reason = sleep_info(self.db, as_of, self.channel_id)
        log.info(
            "Запуск: канал %s «%s», обсуждения %s; пауза=%s; сон=%s (%s); сейчас %s (%s)",
            self.channel_id, channel_title, self.discussion_id, self.is_paused(), asleep, reason,
            fmt_local(as_of), weekday_ru(as_of),
        )
        # Информация о боте, времени бодрствования, ссылка на канал и инструкция — владельцу в ЛС.
        sent = await self.notify_owner(startup_info_text(self, channel_title, channel_username))
        if sent:
            log.info("Стартовое сообщение владельцу отправлено")
        else:
            log.warning("Стартовое сообщение владельцу не отправлено (владелец не начинал чат с ботом?)")

    async def close(self) -> None:
        self._stop.set()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.llm.close()
        await self.tg.close()
        self.db.close()

    async def run(self) -> None:
        await self.start()
        scheduler = asyncio.create_task(self._scheduler_loop())
        maintenance = asyncio.create_task(self._maintenance_loop())
        try:
            await self._poll_loop()
        finally:
            for t in (scheduler, maintenance):
                t.cancel()
            await asyncio.gather(scheduler, maintenance, return_exceptions=True)

    # ------------------------------------------------------------------ long polling
    async def _poll_loop(self) -> None:
        log.info("Long polling запущен")
        while not self._stop.is_set():
            try:
                updates = await self.tg.get_updates(self._offset, poll_timeout=30, allowed_updates=ALLOWED_UPDATES)
                for update in updates:
                    try:
                        self._offset = int(update["update_id"]) + 1
                    except Exception:
                        pass
                    try:
                        await self.handle_update(update)
                    except Exception:
                        log.exception("Ошибка обработки update_id=%s", update.get("update_id"))
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                if exc.code in (401, 404):
                    log.critical("Telegram отверг токен бота (%s). Проверьте BOT_TOKEN (.env или переменные окружения).", exc)
                    await asyncio.sleep(60)
                elif exc.code == 409:
                    log.error("Конфликт long polling (409): похоже, запущен другой экземпляр бота. Жду 15 с.")
                    await asyncio.sleep(15)
                else:
                    log.warning("getUpdates: %s", exc)
                    await asyncio.sleep(3)
            except Exception as exc:
                log.warning("Сбой long polling: %s: %s", type(exc).__name__, exc)
                await asyncio.sleep(3)

    async def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            await handle_callback(self, update["callback_query"])
        elif "my_chat_member" in update:
            await self.handle_my_chat_member(update["my_chat_member"])
        elif "message" in update:
            msg = update["message"]
            chat = msg.get("chat") or {}
            if chat.get("type") == "private":
                sender_id = int((msg.get("from") or {}).get("id") or 0)
                if sender_id == int(self.owner_id) or self.is_creator_message(msg):
                    await handle_private(self, msg)
                else:
                    await handle_user_private(self, msg)
            else:
                await self.handle_chat_message(msg)
        # channel_post (посты в канале) не требуют реакции: бот сам помнит свои посты

    # ------------------------------------------------------------------ сообщения в группах
    async def handle_chat_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        ctype = chat.get("type")
        if ctype not in ("group", "supergroup") or not chat_id:
            return
        if "message_id" not in msg:
            return

        chat_row = self.db.get_chat(chat_id)
        if chat_row is None:
            # Бот уже был в чате до запуска или его добавили без события my_chat_member.
            kind = "discussion" if chat_id == self.discussion_id else "group"
            self.db.ensure_chat(
                chat_id, kind, chat.get("title") or f"Чат {chat_id}", chat.get("username"),
                linked_chat_id=self.channel_id if kind == "discussion" else None,
                enabled_if_new=0,
            )
            await self.notify_new_chat(chat_id)
            return
        if not chat_row["enabled"]:
            return

        sender = msg.get("from") or {}
        sender_chat = msg.get("sender_chat") or {}
        is_auto = bool(msg.get("is_automatic_forward"))
        is_channel_post = is_auto or sender_chat.get("type") == "channel" or (not sender and bool(sender_chat))
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            return

        reply_to = msg.get("reply_to_message") or {}
        reply_from = reply_to.get("from") or {}
        msg_id = int(msg["message_id"])
        msg_date = int(msg.get("date") or now_ts())

        if is_channel_post:
            self.db.add_message(
                chat_id=chat_id,
                message_id=msg_id,
                user_id=sender_chat.get("id") or sender.get("id"),
                username=sender_chat.get("username") or sender.get("username"),
                display_name=sender_chat.get("title") or "Канал",
                is_bot=1,
                is_channel_post=1,
                text=truncate(text, 4000),
                thread_id=msg.get("message_thread_id"),
                created_at=msg_date,
                summarized=1,
            )
            return

        is_anon_admin = int(sender.get("id") or 0) == ANONYMOUS_ADMIN_ID
        is_bot_sender = bool(sender.get("is_bot")) and not is_anon_admin
        if text.startswith("/"):
            # /egh — связь с разработчиком: работает в группах/комментариях всегда,
            # даже во сне и на паузе; в историю чата команду не пишем.
            egh = parse_egh_command(text)
            if egh is not None:
                arg, mention = egh
                bot_username = (self.tg.username or BOT_USERNAME_FALLBACK).lower()
                if mention is None or mention == bot_username:
                    uid_egh = int(sender.get("id") or 0)
                    if uid_egh and not is_bot_sender:
                        await handle_egh_command(self, msg, arg)
                    return
        if is_anon_admin:
            display_name = "Анонимный админ"
            sender_username = None
        else:
            display_name = " ".join(x for x in [sender.get("first_name"), sender.get("last_name")] if x).strip() or sender.get("username") or "Без имени"
            sender_username = sender.get("username")
        uid = sender.get("id")
        reply_to_text = (reply_to.get("text") or reply_to.get("caption") or "").strip()
        inserted = self.db.add_message(
            chat_id=chat_id,
            message_id=msg_id,
            user_id=uid,
            username=sender_username,
            display_name=display_name,
            is_bot=1 if is_bot_sender else 0,
            is_channel_post=0,
            text=text,
            reply_to_message_id=reply_to.get("message_id"),
            reply_to_user_id=reply_from.get("id"),
            reply_to_text=truncate(reply_to_text, 600) if reply_to_text else None,
            thread_id=msg.get("message_thread_id"),
            created_at=msg_date,
        )
        if not inserted:
            return  # дубль после перезапуска
        if is_bot_sender or uid is None:
            return
        if text.startswith("/"):
            return  # команды в группах игнорируем

        now = now_ts()
        if now - msg_date > MESSAGE_MAX_AGE_SECONDS or msg_date > now + 60:
            return
        from_owner = self.is_creator_message(msg, chat_id)
        msg_loc = local_dt(msg_date)
        if msg_loc.hour * 60 + msg_loc.minute < WAKE_MINUTE and not from_owner:
            return  # ночные сообщения не обрабатываем (кроме сообщений создателя)
        if self.is_paused():
            return
        if is_sleeping(self.db, now, self.channel_id) and not from_owner:
            return  # спит — не отвечаем никому, кроме создателя

        direct = self._is_direct(msg, text, reply_to)
        is_comment = self._is_comment(msg, chat_id, reply_to)
        if not direct and not is_comment and not from_owner:
            # По умолчанию AMBIENT_EVAL_PROB = 1.0 — на оценку LLM идут ВСЕ сообщения,
            # и Miniko сама решает, уместно ли ответить. Меньшее значение — лишь для экономии.
            if AMBIENT_EVAL_PROB <= 0 or random.random() >= AMBIENT_EVAL_PROB:
                return

        self._spawn(self._process_reply_task(chat_id, msg, text, direct, is_comment, from_owner))

    def _is_direct(self, msg: dict, text: str, reply_to: dict) -> bool:
        reply_from = reply_to.get("from") or {}
        if self.tg.bot_id and reply_from.get("id") == self.tg.bot_id:
            return True
        bot_username = (self.tg.username or BOT_USERNAME_FALLBACK).lower()
        for ent in msg.get("entities") or []:
            etype = ent.get("type")
            offset = int(ent.get("offset", 0) or 0)
            length = int(ent.get("length", 0) or 0)
            if etype == "mention":
                mention = text[offset:offset + length].lower()
                if mention == "@" + bot_username:
                    return True
            elif etype == "text_mention":
                user = ent.get("user") or {}
                if user.get("id") == self.tg.bot_id:
                    return True
        low = text.lower()
        if "@" + bot_username in low:
            return True
        for alias in PERSONA_ALIASES:
            if alias and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", low):
                return True
        return False

    def _is_comment(self, msg: dict, chat_id: int, reply_to: dict) -> bool:
        if chat_id == self.discussion_id:
            return True
        if reply_to.get("is_automatic_forward"):
            return True
        if (reply_to.get("sender_chat") or {}).get("id") == self.channel_id:
            return True
        return False

    async def _process_reply_task(
        self, chat_id: int, msg: dict, text: str, direct: bool, is_comment: bool, from_owner: bool = False
    ) -> None:
        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            return  # в этом чате уже идёт обдумывание ответа — не копим очередь
        async with lock:
            try:
                await self._reply_in_chat(chat_id, msg, text, direct, is_comment, from_owner)
            except Exception:
                log.exception("Ошибка при подготовке ответа chat=%s", chat_id)
        await self.maybe_summarize(chat_id)

    async def _reply_in_chat(
        self, chat_id: int, msg: dict, text: str, direct: bool, is_comment: bool, from_owner: bool = False
    ) -> None:
        now = now_ts()
        if self.is_paused():
            return
        if is_sleeping(self.db, now, self.channel_id) and not from_owner:
            return
        if not from_owner:
            # Кулдаун и часовой лимит — для обычных участников; сообщения создателя не блокируем.
            if now - self.db.last_reply_ts(chat_id) < REPLY_COOLDOWN_SECONDS:
                return
            if self.db.count_replies_since(chat_id, now - 3600) >= MAX_REPLIES_PER_HOUR:
                return

        chat_row = self.db.get_chat(chat_id) or {}
        chat_title = chat_row["title"] or "чат"
        trigger = "direct" if direct else ("comment" if is_comment else "ambient")
        reply_to = msg.get("reply_to_message") or {}
        post_context = ""
        if reply_to.get("is_automatic_forward") or (reply_to.get("sender_chat") or {}).get("id") == self.channel_id:
            post_context = reply_to.get("text") or reply_to.get("caption") or ""
        if is_comment and not post_context:
            latest_post = self.db.latest_channel_post(chat_id)
            if latest_post is not None:
                post_context = latest_post["text"] or ""
        chat_type_ru = "комментарии под постами канала" if is_comment else "группа"

        try:
            decision = await decide_reply(
                self.llm,
                self.db,
                chat_id=chat_id,
                chat_title=chat_title,
                chat_type_ru=chat_type_ru,
                target=msg,
                trigger_kind=trigger,
                post_context=post_context,
                now=now,
            )
        except Exception as exc:
            log.warning("decide_reply failed chat=%s: %s: %s", chat_id, type(exc).__name__, exc)
            return

        if not decision.get("reply") or not decision.get("text"):
            log.info("Без ответа: chat=%s trigger=%s msg_id=%s", chat_id, trigger, msg.get("message_id"))
            return

        answer = decision["text"].strip()
        if not from_owner and is_sleeping(self.db, now_ts(), self.channel_id):
            log.info("Уснула — ответ chat=%s msg_id=%s не отправлен", chat_id, msg.get("message_id"))
            return
        try:
            ids = await self.tg.send_long_message(
                chat_id, answer, reply_to_message_id=int(msg["message_id"])
            )
        except TelegramError as exc:
            log.warning("Не удалось отправить ответ chat=%s: %s", chat_id, exc)
            await self.notify_owner(f"⚠️ Не смогла ответить в чате «{chat_title}» (id {chat_id}): {exc}")
            return

        bot_msg_id = ids[0] if ids else None
        now2 = now_ts()
        if bot_msg_id is not None:
            self.db.add_message(
                chat_id=chat_id,
                message_id=bot_msg_id,
                user_id=self.tg.bot_id,
                username=self.tg.username,
                display_name="Miniko",
                is_bot=1,
                text=answer,
                created_at=now2,
            )
        self.db.add_reply_log(chat_id, int(msg["message_id"]), bot_msg_id, now2, answer)
        log.info(
            "Ответила: chat=%s trigger=%s в ответ на msg_id=%s -> bot_msg_id=%s (%s символов): %r",
            chat_id, trigger, msg.get("message_id"), bot_msg_id, len(answer), truncate(answer, 120),
        )

    async def maybe_summarize(self, chat_id: int, force: bool = False) -> None:
        lock = self._summary_locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            try:
                changed = await summarize_chat_if_needed(self.db, self.llm, chat_id, force=force)
            except Exception as exc:
                log.warning("Суммирование памяти не удалось chat=%s: %s: %s", chat_id, type(exc).__name__, exc)
                return
            if changed:
                log.info("Память чата %s обновлена", chat_id)

    async def _maintenance_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.sleep(20)
                for c in self.db.enabled_group_chats():
                    await self.maybe_summarize(int(c["chat_id"]))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка в maintenance loop")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ планировщик
    async def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._scheduler_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка в планировщике")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    async def _scheduler_tick(self) -> None:
        now = now_ts()
        if self.is_paused():
            return
        ch = self.db.get_chat(self.channel_id)
        if not ch or not ch["enabled"]:
            return
        date = local_date_str(now)

        # 1. Просроченные слоты сегодняшнего дня помечаем пропущенными.
        for row in self.db.pending_slots(date, self.channel_id):
            if int(row["window_end"]) <= now:
                self.db.update_slot(date, int(row["slot"]), self.channel_id, status="missed", decided_at=now)
                log.info("Слот пропущен (окно закрылось): %s слот %s", date, row["slot"])

        # 2. План на день (LLM вызывается только если плана ещё нет и окна активны).
        result = await ensure_day_plan(self.db, self.llm, now, self.channel_id)
        if not result:
            return

        # 3. Публикация постов, время которых пришло.
        for row in self.db.due_slots(now, self.channel_id):
            fresh = self.db.get_slot(row["date"], int(row["slot"]), int(row["channel_id"]))
            if not fresh or fresh["status"] != "pending":
                continue
            now2 = now_ts()
            if int(fresh["window_end"]) <= now2:
                self.db.update_slot(fresh["date"], int(fresh["slot"]), int(fresh["channel_id"]), status="missed", decided_at=now2)
                log.info("Слот пропущен (окно закрылось): %s слот %s", fresh["date"], fresh["slot"])
                continue
            await self._run_slot(dict(fresh))

    async def _run_slot(self, row: dict) -> None:
        date = row["date"]
        slot = int(row["slot"])
        cid = int(row["channel_id"])
        attempts = int(row["attempts"] or 0) + 1
        self.db.update_slot(date, slot, cid, attempts=attempts)
        now = now_ts()

        plan_row = self.db.get_day_plan(date, cid)
        plan = dict(plan_row) if plan_row else None
        state = get_state(self.db)
        recent = self.db.recent_posts(cid, 6)

        try:
            result = await generate_post(
                self.llm, plan=plan, state=state, recent_posts=recent, slot=slot, now=now, test_mode=False
            )
        except Exception as exc:
            log.warning("Генерация поста не удалась (date=%s slot=%s attempt=%s): %s: %s", date, slot, attempts, type(exc).__name__, exc)
            if attempts >= MAX_SLOT_ATTEMPTS:
                self.db.update_slot(date, slot, cid, status="failed", decided_at=now_ts())
                await self.notify_owner(
                    f"⚠️ Не смогла сгенерировать пост {date}, слот {slot} ({SLOT_NAMES.get(slot, '')}, {window_label(slot)}). "
                    f"Попытки закончились. Ошибка: {type(exc).__name__}: {str(exc)[:200]}"
                )
            return

        if not result.get("post") or not result.get("text"):
            self.db.update_slot(date, slot, cid, status="skipped", action="skip", decided_at=now_ts())
            log.info("Слот %s (%s) пропущен по решению Miniko: %s", slot, date, result.get("reason"))
            return

        text = result["text"].strip()
        try:
            ids = await self.tg.send_long_message(cid, text)
        except TelegramError as exc:
            log.warning("Публикация не удалась (date=%s slot=%s): %s", date, slot, exc)
            self.db.update_slot(date, slot, cid, status="failed", decided_at=now_ts())
            await self.notify_owner(
                f"⚠️ Не смогла опубликовать пост {date}, слот {slot} ({SLOT_NAMES.get(slot, '')}, {window_label(slot)}): {exc}"
            )
            return

        posted_at = now_ts()
        msg_id = ids[0] if ids else None
        self.db.update_slot(
            date, slot, cid,
            status="posted", action="post", post_text=text, post_message_id=msg_id,
            posted_at=posted_at, decided_at=posted_at,
        )
        self.db.add_post(cid, msg_id, date, slot, text, posted_at)
        append_diary(self.db, {"date": date, "time": local_hm(posted_at), "slot": slot, "text": truncate(text, 400)})
        asleep_now, why = sleep_info(self.db, posted_at, cid)
        log.info(
            "Пост опубликован: %s слот %s, msg_id=%s, %s символов; сон сейчас=%s (%s)",
            date, slot, msg_id, len(text), asleep_now, why,
        )

    # ------------------------------------------------------------------ сервисные события и уведомления
    async def notify_owner(self, text: str, reply_markup: dict | None = None) -> bool:
        chunks = split_text(text, 4000)
        for i, chunk in enumerate(chunks):
            try:
                await self.tg.send_message(
                    self.owner_id, chunk, reply_markup=reply_markup if i == len(chunks) - 1 else None
                )
            except TelegramError as exc:
                log.warning("Не удалось уведомить владельца: %s", exc)
                return False
        return True

    async def notify_new_chat(self, chat_id: int) -> None:
        row = self.db.get_chat(chat_id)
        if not row:
            return
        title = row["title"] or str(chat_id)
        kind = {"discussion": "группа обсуждений", "group": "группа", "channel": "канал"}.get(row["kind"], row["kind"])
        await self.notify_owner(
            f"➕ Бот получил доступ к чату «{title}» ({kind}, id {chat_id}).\n"
            "Включить общение в этом чате?",
            reply_markup=single_toggle_markup(chat_id, bool(row["enabled"])),
        )

    async def handle_my_chat_member(self, m: dict) -> None:
        chat = m.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return
        chat_id = int(chat_id)
        ctype = chat.get("type")
        title = chat.get("title") or str(chat_id)
        username = chat.get("username")
        new_status = (m.get("new_chat_member") or {}).get("status")
        old_status = (m.get("old_chat_member") or {}).get("status")

        if new_status in ("left", "kicked"):
            row = self.db.get_chat(chat_id)
            if row:
                was_enabled = bool(row["enabled"])
                self.db.set_chat_enabled(chat_id, 0)
                if was_enabled or chat_id in (self.channel_id, self.discussion_id):
                    await self.notify_owner(f"⚠️ Бота удалили из чата «{title}» (id {chat_id}). Чат выключен.")
            return

        if new_status not in ("member", "administrator", "creator"):
            return

        if ctype == "channel":
            if chat_id == self.channel_id:
                linked = chat.get("linked_chat_id") or self.discussion_id
                self.db.ensure_chat(chat_id, "channel", title, username, linked_chat_id=linked, enabled_if_new=1)
                if linked:
                    self.discussion_id = int(linked)
                    self.db.ensure_chat(self.discussion_id, "discussion", None, None, linked_chat_id=chat_id, enabled_if_new=1)
                await self.notify_owner(f"✅ Бот добавлен/назначен админом в основной канал «{title}» (id {chat_id}).")
            else:
                self.db.ensure_chat(chat_id, "channel", title, username, enabled_if_new=0)
                await self.notify_owner(
                    f"ℹ️ Бота добавили в канал «{title}» (id {chat_id}). Автопостинг настроен только на основной канал, "
                    "поэтому этот канал не включён."
                )
        elif ctype in ("group", "supergroup"):
            row = self.db.get_chat(chat_id)
            kind = "discussion" if chat_id == self.discussion_id else "group"
            if row is None:
                self.db.ensure_chat(
                    chat_id, kind, title, username,
                    linked_chat_id=self.channel_id if kind == "discussion" else None,
                    enabled_if_new=0,
                )
                await self.notify_owner(
                    f"➕ Бота добавили в чат «{title}» (id {chat_id}).\nВключить общение в этом чате?",
                    reply_markup=single_toggle_markup(chat_id, False),
                )
            elif not row["enabled"] and old_status in ("left", "kicked"):
                await self.notify_owner(
                    f"➕ Бота снова добавили в чат «{title}» (id {chat_id}).\nВключить общение в этом чате?",
                    reply_markup=single_toggle_markup(chat_id, False),
                )


# ---------------------------------------------------------------------------
# Запуск процесса
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8"
    )
    handler.setFormatter(formatter)
    handlers: list[logging.Handler] = [handler]
    # На Linux/в контейнере (BotHost и т.п.) дублируем лог в stdout — его видно в логах панели.
    # На Windows по умолчанию пишем только в файл (консоль может не переваривать эмодзи);
    # включить вывод в консоль можно переменной MINIKO_CONSOLE_LOG=1.
    if os.name != "nt" or os.getenv("MINIKO_CONSOLE_LOG", "").strip().lower() in ("1", "true", "yes"):
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        handlers.append(stream)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.client").setLevel(logging.WARNING)


def acquire_single_instance_lock() -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # На Linux SO_REUSEADDR не даёт двум слушающим сокетам занять один порт,
        # но избавляет от ложного «порт занят» после быстрого перезапуска контейнера.
        # На Windows этот флаг, наоборот, разрешал бы второй экземпляр — не ставим.
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


async def amain() -> int:
    lock = acquire_single_instance_lock()
    if lock is None:
        log.error("Другой экземпляр бота уже запущен (порт %s занят). Выход.", SINGLE_INSTANCE_PORT)
        return 0

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    pid_path = LOG_DIR / "bot.pid"
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    app = BotApp()

    # На сервере (BotHost и т.п.) при перезапуске/деплое приходит SIGTERM — завершаемся
    # аккуратно: отменяем long polling, закрываем Telegram/Gemini и базу (чекпоинт WAL).
    current = asyncio.current_task()
    loop = asyncio.get_running_loop()
    if current is not None and os.name != "nt":
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, current.cancel)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    try:
        await app.run()
    except asyncio.CancelledError:
        log.info("Получен сигнал остановки — завершаю работу")
    finally:
        try:
            await app.close()
        finally:
            try:
                if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_path.unlink()
            except Exception:
                pass
            lock.close()
    return 0


def main() -> int:
    setup_logging()
    log.info("=== Запуск Miniko bot (pid %s) ===", os.getpid())
    if not BOT_TOKEN:
        log.error("BOT_TOKEN не задан (ни в .env, ни в переменных окружения) — запуск невозможен.")
        return 0
    if not GEMINI_API_KEY:
        log.error("GEMINI_API_KEY не задан (ни в .env, ни в переменных окружения) — запуск невозможен.")
        return 0
    if not OWNER_ID:
        log.error("OWNER_ID не задан (ни в .env, ни в переменных окружения) — запуск невозможен.")
        return 0
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        log.info("Остановлено пользователем (Ctrl+C)")
        return 0


if __name__ == "__main__":
    sys.exit(main())
