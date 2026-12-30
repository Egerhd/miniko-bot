"""Команда /egh — связь с разработчиком.

Пользователь пишет /egh <сообщение> в личке с ботом или в подключённой
группе/комментариях — сообщение вместе с данными отправителя приходит
разработчику (владельцу) в личку от имени бота. Команда работает всегда,
даже когда Miniko спит или стоит на паузе. Есть простой лимит от спама.
"""
from __future__ import annotations

import logging
import math

from bot_api import TelegramError
from config import fmt_local, now_ts

log = logging.getLogger("devcontact")

MAX_REPORT_CHARS = 2000
REPORT_RATE_LIMIT = 5
REPORT_RATE_WINDOW_SECONDS = 3600
ANONYMOUS_ADMIN_ID = 1087968824


def parse_command(text: str) -> tuple[str | None, str, str | None]:
    """Разбирает команду вида /egh@Bot текст → (cmd, arg, mention)."""
    if not text.startswith("/"):
        return None, "", None
    parts = text.split(None, 1)
    head = parts[0][1:]
    mention = None
    if "@" in head:
        head, mention = head.split("@", 1)
        mention = mention.lower()
    arg = parts[1] if len(parts) > 1 else ""
    return head.lower(), arg, mention


def parse_egh_command(text: str) -> tuple[str, str | None] | None:
    """Если это команда /egh — вернуть (аргумент, упоминание бота), иначе None."""
    cmd, arg, mention = parse_command(text)
    if cmd != "egh":
        return None
    return arg, mention


async def _send(app, chat_id: int, text: str, reply_to: int | None = None) -> None:
    try:
        if reply_to is not None:
            await app.tg.send_long_message(chat_id, text, reply_to_message_id=reply_to)
        else:
            await app.tg.send_long_message(chat_id, text)
    except TelegramError as exc:
        log.warning("egh: не удалось отправить ответ chat=%s: %s", chat_id, exc)


def _display_sender(sender: dict) -> tuple[str, str | None, int]:
    uid = int(sender.get("id") or 0)
    if uid == ANONYMOUS_ADMIN_ID:
        return "Анонимный админ", None, uid
    name = " ".join(x for x in [sender.get("first_name"), sender.get("last_name")] if x).strip()
    username = sender.get("username")
    if not name:
        name = f"@{username}" if username else "Без имени"
    return name, username, uid


def _chat_link(chat_id: int, message_id: int | None) -> str | None:
    s = str(chat_id)
    if s.startswith("-100") and message_id:
        return f"https://t.me/c/{s[4:]}/{int(message_id)}"
    return None


def _owner_report_text(msg: dict, arg: str, now: int) -> str:
    sender = msg.get("from") or {}
    chat = msg.get("chat") or {}
    chat_id = int(chat.get("id") or 0)
    chat_type = chat.get("type")
    name, username, uid = _display_sender(sender)
    who = name + (f" (@{username})" if username and name != f"@{username}" else "")
    lines = ["🛠 Сообщение разработчику (/egh)", f"От: {who}, id {uid}"]
    if username:
        lines.append(f"Профиль: https://t.me/{username}")
    if chat_type == "private":
        lines.append("Чат: личка с ботом")
    else:
        title = chat.get("title") or f"Чат {chat_id}"
        line = f"Чат: «{title}» (id {chat_id})"
        link = _chat_link(chat_id, msg.get("message_id"))
        if link:
            line += f"\nСсылка: {link}"
        lines.append(line)
        thread_id = msg.get("message_thread_id")
        if thread_id:
            lines.append(f"Тема: {thread_id}")
    lines.append(f"Время: {fmt_local(now)}")
    lines.append("")
    lines.append(arg)
    return "\n".join(lines)


async def handle_egh_command(app, msg: dict, arg: str) -> None:
    """Обрабатывает /egh <сообщение>: пересылает его разработчику в ЛС."""
    sender = msg.get("from") or {}
    chat = msg.get("chat") or {}
    chat_id = int(chat.get("id") or 0)
    message_id = msg.get("message_id")
    chat_type = chat.get("type")
    reply_to = int(message_id) if chat_type in ("group", "supergroup") and message_id else None
    if sender.get("is_bot") and int(sender.get("id") or 0) != ANONYMOUS_ADMIN_ID:
        return
    user_id = int(sender.get("id") or 0)
    if not user_id or not chat_id:
        return

    # В личке создателю команда не нужна (он и есть разработчик) — поясняем.
    if chat_type == "private" and int(user_id) == int(app.owner_id):
        await _send(
            app, chat_id,
            "🛠 Это команда связи с разработчиком для пользователей: сообщения по /egh приходят тебе сюда в ЛС.",
        )
        return

    text = (arg or "").strip()
    if not text:
        await _send(
            app, chat_id,
            "🛠 Напиши сообщение разработчику одной командой:\n"
            f"/egh <текст> (до {MAX_REPORT_CHARS} символов).\n"
            "Можно описать проблему или вопрос — сообщение придёт разработчику вместе с твоим именем и @username.",
            reply_to=reply_to,
        )
        return
    if len(text) > MAX_REPORT_CHARS:
        await _send(
            app, chat_id,
            f"🙀 Слишком длинное сообщение: {len(text)} символов, а можно максимум {MAX_REPORT_CHARS}. "
            "Сократи, пожалуйста, и отправь снова.",
            reply_to=reply_to,
        )
        return

    now = now_ts()
    since = now - REPORT_RATE_WINDOW_SECONDS
    db = app.db
    used = db.count_dev_reports_since(user_id, since)
    if used >= REPORT_RATE_LIMIT:
        oldest = db.oldest_dev_report_since(user_id, since)
        if oldest is not None:
            wait_min = max(1, math.ceil((oldest + REPORT_RATE_WINDOW_SECONDS - now) / 60))
            wait_text = f"Попробуй снова примерно через {wait_min} мин."
        else:
            wait_text = "Попробуй позже."
        log.info("egh: лимит user=%s (%s/%s за час)", user_id, used, REPORT_RATE_LIMIT)
        await _send(
            app, chat_id,
            f"🐾 Слишком много сообщений разработчику: лимит {REPORT_RATE_LIMIT} в час. {wait_text}",
            reply_to=reply_to,
        )
        return

    report = _owner_report_text(msg, text, now)
    delivered = await app.notify_owner(report)
    db.add_dev_report(
        user_id=user_id,
        chat_id=chat_id,
        message_id=int(message_id) if message_id else None,
        text=text,
        delivered=1 if delivered else 0,
        created_at=now,
    )
    if not delivered:
        log.warning("egh: не удалось доставить сообщение разработчику user=%s chat=%s", user_id, chat_id)
        await _send(
            app, chat_id,
            "😿 Не получилось передать сообщение разработчику. Попробуй ещё раз чуть позже.",
            reply_to=reply_to,
        )
        return
    log.info("egh: сообщение user=%s chat=%s (%s символов) передано разработчику", user_id, chat_id, len(text))
    await _send(
        app, chat_id,
        "✅ Сообщение передано разработчику. Спасибо!",
        reply_to=reply_to,
    )
