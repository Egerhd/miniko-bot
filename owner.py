"""Личные сообщения владельца: настройка, добавление чатов, статистика."""
from __future__ import annotations

import logging
import re

from bot_api import TelegramError
from config import (
    SLOT_NAMES,
    fmt_local,
    local_date_str,
    local_hm,
    now_ts,
    start_of_local_day_ts,
    weekday_ru,
    window_bounds,
    window_label,
)
from meow import handle_dm_text, handle_meow_command, public_info_text
from persona import (
    append_diary,
    generate_post,
    get_state,
    load_persona_prompt,
    save_persona_prompt,
    sleep_info,
)
from textutil import truncate

log = logging.getLogger("owner")

KIND_RU = {"channel": "канал", "discussion": "обсуждения", "group": "группа"}

COMMANDS_HELP = """Команды (только в личке, только для владельца):
/status — состояние, настроение, план и слоты на сегодня
/plan — план на сегодня
/chats — список чатов и переключатели вкл/выкл
/channels — каналы и кнопки вкл/выкл (отключение основного канала останавливает посты в него)
/add @username или id — добавить/включить чат (бот уже должен быть в нём)
/enable id — включить чат
/disable id — выключить чат
/pause — пауза (не публиковать и не отвечать)
/resume — снять с паузы
/skip_today — пропустить оставшиеся посты сегодня
/testpost — сгенерировать тестовый пост (не публикуя)
/postnow — сгенерировать и опубликовать пост прямо сейчас
/memory — что бот помнит о чатах
/facts id — факты о людях в чате
/forget id — очистить память чата
/prompt — показать промпт персоны
/setprompt текст — заменить промпт персоны
/meow [промпт] — личный промпт до 1000 символов и общение в ЛС (лимит 5 сообщений в час)
/stats — статистика и расходы LLM
/help — эта справка

Связь с разработчиком для пользователей: /egh <сообщение> (в личке или в группах) — сообщение
приходит тебе в ЛС с именем, @username, id и ссылкой на чат; работает даже во сне и на паузе.

В группах и комментариях бот общается сам; в личке — настройка и /meow."""


def single_toggle_markup(chat_id: int, enabled: int | bool) -> dict:
    label = "🔴 Выключить" if enabled else "🟢 Включить"
    return {"inline_keyboard": [[{"text": label, "callback_data": f"toggle:{chat_id}"}]]}


def chats_markup(db) -> dict | None:
    rows = []
    for c in db.list_chats():
        enabled = bool(c["enabled"])
        dot = "🟢" if enabled else "🔴"
        state = "вкл" if enabled else "выкл"
        kind = KIND_RU.get(c["kind"], c["kind"])
        title = truncate(c["title"] or str(c["chat_id"]), 28)
        label = truncate(f"{dot} {title} — {kind} — {state}", 64)
        rows.append([{"text": label, "callback_data": f"chats_toggle:{c['chat_id']}"}])
    return {"inline_keyboard": rows} if rows else None


def channels_markup(db, main_channel_id: int) -> dict | None:
    """Кнопки для /channels: переключатель основного канала (и любого включённого неосновного)."""
    rows = []
    for c in db.list_chats():
        if c["kind"] != "channel":
            continue
        is_main = int(c["chat_id"]) == int(main_channel_id)
        if not is_main and not c["enabled"]:
            continue  # не основной и выключен — кнопка не нужна
        enabled = bool(c["enabled"])
        dot = "🟢" if enabled else "🔴"
        action = "отключить" if enabled else "включить"
        title = truncate(c["title"] or str(c["chat_id"]), 28)
        label = truncate(f"{dot} {title} — {action}", 64)
        rows.append([{"text": label, "callback_data": f"channels_toggle:{c['chat_id']}"}])
    return {"inline_keyboard": rows} if rows else None


def _channels_text(app) -> str:
    db = app.db
    lines = ["📺 Каналы:"]
    any_channel = False
    for c in db.list_chats():
        if c["kind"] != "channel":
            continue
        any_channel = True
        enabled = bool(c["enabled"])
        flag = "🟢 вкл" if enabled else "🔴 выкл"
        if int(c["chat_id"]) == int(app.channel_id):
            note = "основной — сюда идёт автопостинг"
        else:
            note = "не основной — не обслуживается"
        lines.append(f"• «{c['title'] or '—'}» — id {c['chat_id']} — {flag} ({note})")
    if not any_channel:
        lines.append("(пока нет)")
    lines += [
        "",
        "Нажми на кнопку ниже, чтобы включить или отключить основной канал.",
        "Отключённый основной канал: посты по расписанию и /postnow в него не публикуются; "
        "ответы в комментариях, группах и /meow продолжают работать (если бот не на паузе).",
        "Также можно командами: /disable <id или @username> и /enable <id или @username>.",
    ]
    return "\n".join(lines)


def _parse_command(text: str) -> tuple[str | None, str]:
    if not text.startswith("/"):
        return None, ""
    parts = text.split(None, 1)
    cmd = parts[0][1:]
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]
    arg = parts[1] if len(parts) > 1 else ""
    return cmd.lower(), arg


async def _resolve_chat_id(app, raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    m = re.search(r"t\.me/([A-Za-z0-9_]+)", raw)
    if m and not raw.rstrip("/").split("/")[-1].startswith("+"):
        raw = "@" + m.group(1)
    if not raw.startswith("@"):
        raw = "@" + raw
    try:
        chat = await app.tg.get_chat(raw)
        return int(chat["id"])
    except TelegramError:
        return None


def _slot_line(row, slot: int) -> str:
    label = f"{slot}. {SLOT_NAMES[slot]} ({window_label(slot)})"
    if row is None:
        return f"{label}: — нет данных"
    status = row["status"]
    if status == "pending":
        when = local_hm(row["planned_at"]) if row["planned_at"] else "?"
        return f"{label}: ⏳ запланирован на {when}"
    if status == "posted":
        return f"{label}: ✅ опубликован в {local_hm(row['posted_at'])} (msg {row['post_message_id']})"
    if status == "skipped":
        return f"{label}: ⏭ пропущен (по решению Miniko)"
    if status == "missed":
        return f"{label}: ➖ пропущен (окно закрыто / ПК был выключен)"
    if status == "failed":
        return f"{label}: ⚠️ ошибка публикации"
    return f"{label}: {status}"


def _mode_line(app) -> str:
    paused = app.is_paused()
    asleep, sleep_reason = sleep_info(app.db, now_ts(), app.channel_id)
    mode = "⏸ НА ПАУЗЕ (не публикую и не отвечаю)" if paused else "▶️ активна"
    sleep = f"😴 спит: {sleep_reason}" if asleep else f"👀 {sleep_reason}"
    return f"Режим: {mode}\nСон: {sleep}"


def _status_text(app) -> str:
    db = app.db
    now = now_ts()
    date = local_date_str(now)
    state = get_state(db)
    lines = [
        "📊 Статус Miniko",
        f"Сейчас: {fmt_local(now)}, {weekday_ru(now)}",
        _mode_line(app),
        "",
        "🧠 Состояние:",
        f"Настроение: {state.get('mood') or '—'}",
        f"Энергия: {state.get('energy', 5)}/10",
        f"Планы: {state.get('plans') or '—'}",
        "",
    ]
    plan = db.get_day_plan(date, app.channel_id)
    if plan:
        lines.append(f"📅 План на {date}:")
        lines.append(f"Настроение дня: {plan['mood'] or '—'}")
        lines.append(f"Планы дня: {plan['plans'] or '—'}")
    else:
        lines.append(f"📅 План на {date}: ещё не составлен")
    for slot in (1, 2, 3):
        lines.append(_slot_line(db.get_slot(date, slot, app.channel_id), slot))

    lines.append("")
    lines.append("💬 Чаты:")
    chats = db.list_chats()
    if not chats:
        lines.append("(пока нет)")
    for c in chats:
        kind = KIND_RU.get(c["kind"], c["kind"])
        flag = "🟢 вкл" if c["enabled"] else "🔴 выкл"
        lines.append(f"• {c['title'] or '—'} — {kind} — id {c['chat_id']} — {flag}")

    day_start = start_of_local_day_ts(now)
    usage = db.llm_usage_since(day_start)
    lines += [
        "",
        f"Сегодня: постов по расписанию {db.count_posts_today(date, app.channel_id)}, "
        f"ответов {db.count_replies_total(day_start)}, "
        f"LLM-вызовов {usage['calls']} (ошибок {usage['errors']}, токенов {usage['tokens']})",
    ]
    return "\n".join(lines)


async def _send(app, chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    try:
        await app.tg.send_long_message(chat_id, text, reply_markup=reply_markup)
    except TelegramError as exc:
        log.warning("Не удалось отправить сообщение владельцу: %s", exc)


def _help_text(app) -> str:
    now = now_ts()
    return (
        "👋 Привет! Я Miniko. Здесь, в личке, я настраиваюсь (команды ниже), а общаюсь с людьми "
        "в канале, комментариях и подключённых группах.\n"
        "А ещё по команде /meow можно задать свой промпт (до 1000 символов) и пообщаться со мной "
        "в этом образе прямо в личке — лимит 5 сообщений в час.\n\n"
        f"{_mode_line(app)}\nСейчас: {fmt_local(now)}, {weekday_ru(now)}\n\n"
        + COMMANDS_HELP
    )


OWNER_SETUP_HELP = """⚙️ Инструкция по настройке (только для создателя, команды работают только в этом личке):
• /status — режим, настроение, план и слоты на сегодня, список чатов
• /chats — чаты и кнопки вкл/выкл; /add @username или id — подключить чат (бота уже добавили)
• /channels — каналы и кнопки вкл/выкл (отключение основного канала останавливает посты в него; /disable и /enable тоже работают)
• /pause и /resume — пауза и возобновление работы
• /skip_today — пропустить оставшиеся посты сегодня
• /testpost — тестовый пост в ЛС (не в канал); /postnow — опубликовать пост прямо сейчас
• /prompt и /setprompt <текст> — показать или заменить промпт персоны (или файл prompts/persona.md)
• /memory, /facts <id>, /forget <id> — память чатов
• /stats — статистика и расход LLM
• /help — полная справка по командам
• /meow [промпт] — личный промпт до 1000 символов и общение со мной в ЛС (лимит 5 сообщений в час)
• /egh <сообщение> (для пользователей) — связь с разработчиком: сообщения приходят тебе в ЛС, работают даже во сне и на паузе

📖 Подробная инструкция: INSTRUCTION.md в папке бота."""


def startup_info_text(app, channel_title: str, channel_username: str) -> str:
    """Стартовое сообщение владельцу (создателю): публичная информация + инструкция по настройке.

    Публичная часть (о боте, время бодрствования, канал, /meow) одинакова для всех и показывается
    обычным людям по /start; блок команд создателя добавляется только в сообщение владельцу.
    """
    now = now_ts()
    return (
        "🐾 Miniko запущена и готова к работе!\n\n"
        + public_info_text(app, channel_title, channel_username)
        + f"\n\n📊 Сейчас: {fmt_local(now)}, {weekday_ru(now)}\n{_mode_line(app)}\n\n"
        + OWNER_SETUP_HELP
    )


async def handle_private(app, msg: dict) -> None:
    sender = msg.get("from") or {}
    is_creator = bool(app.is_creator_message(msg)) if hasattr(app, "is_creator_message") else False
    if int(sender.get("id") or 0) != int(app.owner_id) and not is_creator:
        return  # в личке обслуживаем только создателя
    chat_id = int(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    if not text:
        await _send(app, chat_id, "Я понимаю только текст. /help — список команд.")
        return
    cmd, arg = _parse_command(text)
    if cmd is None:
        await handle_dm_text(app, msg, text)
        return
    if cmd == "meow":
        await handle_meow_command(app, msg, arg)
        return
    if cmd == "egh":
        await _send(
            app, chat_id,
            "🛠 Команда /egh — для пользователей: сообщения по ней приходят тебе сюда в ЛС "
            "(имя, @username, id, чат и текст). Работает даже во сне и на паузе; "
            "лимит — 5 сообщений в час с человека.",
        )
        return

    db = app.db
    now = now_ts()
    date = local_date_str(now)

    if cmd in ("start", "help"):
        await _send(app, chat_id, _help_text(app))

    elif cmd == "status":
        await _send(app, chat_id, _status_text(app))

    elif cmd == "pause":
        app.set_paused(True)
        await _send(app, chat_id, "⏸ Пауза включена: не публикую посты и не отвечаю в чатах. /resume — продолжить.")

    elif cmd == "resume":
        app.set_paused(False)
        await _send(
            app, chat_id,
            "▶️ Пауза снята. Публикации и ответы снова работают.\n" + _mode_line(app),
        )

    elif cmd == "plan":
        plan = db.get_day_plan(date, app.channel_id)
        if not plan:
            await _send(app, chat_id, f"📅 Плана на {date} ещё нет. Он появится после 08:00 (или после снятия с паузы), если остались активные окна.")
        else:
            lines = [
                f"📅 План на {date}",
                f"Настроение: {plan['mood'] or '—'}",
                f"Энергия: {plan['energy']}/10",
                f"Планы: {plan['plans'] or '—'}",
                "",
            ]
            for slot in (1, 2, 3):
                lines.append(_slot_line(db.get_slot(date, slot, app.channel_id), slot))
            await _send(app, chat_id, "\n".join(lines))

    elif cmd == "chats":
        chats = db.list_chats()
        if not chats:
            await _send(app, chat_id, "Чатов пока нет.")
        else:
            lines = ["💬 Чаты (нажми на кнопку, чтобы включить или выключить):"]
            for c in chats:
                kind = KIND_RU.get(c["kind"], c["kind"])
                lines.append(f"• {c['title'] or '—'} — {kind} — id {c['chat_id']}")
            await _send(app, chat_id, "\n".join(lines), reply_markup=chats_markup(db))

    elif cmd == "channels":
        await _send(app, chat_id, _channels_text(app), reply_markup=channels_markup(db, app.channel_id))

    elif cmd == "add":
        await _cmd_add(app, chat_id, arg)

    elif cmd in ("enable", "disable"):
        if not arg.strip():
            await _send(app, chat_id, f"Использование: /{cmd} <id или @username>")
            return
        cid = await _resolve_chat_id(app, arg)
        if cid is None:
            await _send(app, chat_id, "Не нашла такой чат. Укажите числовой id или @username канала/группы.")
            return
        row = db.get_chat(cid)
        if not row:
            await _send(app, chat_id, f"Чат {cid} не найден в списке. Сначала добавьте бота в чат и используйте /add.")
            return
        enabled = 1 if cmd == "enable" else 0
        is_channel = row["kind"] == "channel"
        is_main_channel = is_channel and int(cid) == int(app.channel_id)
        title = row["title"] or cid
        if is_channel and not is_main_channel and enabled:
            await _send(
                app, chat_id,
                f"Канал «{title}» (id {cid}) не основной: автопостинг идёт только в основной канал "
                f"«{app.db.get_chat(app.channel_id)['title'] if app.db.get_chat(app.channel_id) else app.channel_id}» "
                f"(id {app.channel_id}). Включать его не нужно — он не обслуживается.",
            )
            return
        db.set_chat_enabled(cid, enabled)
        if is_main_channel and not enabled:
            await _send(
                app, chat_id,
                f"🔴 Основной канал «{title}» (id {cid}) отключён: посты по расписанию и /postnow в него "
                "не публикуются. Ответы в комментариях, группах и /meow продолжают работать. "
                f"Включить обратно: /enable {cid} или /channels.",
            )
        elif is_main_channel and enabled:
            await _send(
                app, chat_id,
                f"🟢 Основной канал «{title}» (id {cid}) включён: посты по расписанию и /postnow снова "
                "публикуются (если бот не на паузе).",
            )
        elif is_channel:
            await _send(app, chat_id, f"🔴 Канал «{title}» (id {cid}) отключён.")
        else:
            await _send(app, chat_id, f"{'🟢 Включён' if enabled else '🔴 Выключен'} чат «{title}» (id {cid}).")

    elif cmd == "skip_today":
        count = db.skip_pending_slots(date, app.channel_id, now)
        if count:
            await _send(app, chat_id, f"⏭ Пропускаю оставшиеся посты на сегодня ({count} шт.). Память и настроение сохранены.")
        else:
            await _send(app, chat_id, "На сегодня не осталось запланированных постов.")

    elif cmd == "testpost":
        await _cmd_testpost(app, chat_id, publish=False)

    elif cmd == "postnow":
        await _cmd_testpost(app, chat_id, publish=True)

    elif cmd == "memory":
        await _cmd_memory(app, chat_id)

    elif cmd == "facts":
        await _cmd_facts(app, chat_id, arg)

    elif cmd == "forget":
        await _cmd_forget(app, chat_id, arg)

    elif cmd == "prompt":
        prompt = load_persona_prompt()
        await _send(app, chat_id, "🧠 Текущий промпт персоны:\n\n" + prompt)

    elif cmd == "setprompt":
        new_prompt = arg.strip()
        if not new_prompt:
            await _send(app, chat_id, "Использование: /setprompt <текст промпта> (одним сообщением, до 4096 символов). "
                                       "Длинный промпт удобнее отредактировать в файле prompts/persona.md.")
            return
        save_persona_prompt(new_prompt)
        await _send(app, chat_id, f"✅ Промпт сохранён ({len(new_prompt)} символов). Новые посты и ответы будут использовать его.")

    elif cmd == "stats":
        await _cmd_stats(app, chat_id)

    else:
        await _send(app, chat_id, "Не знаю такой команды. /help — список команд.")


async def _cmd_add(app, chat_id: int, arg: str) -> None:
    db = app.db
    target = arg.strip()
    if not target:
        await _send(app, chat_id, "Использование: /add @username или /add -1001234567890\nБот уже должен быть добавлен в этот чат (в группы — участником или админом, в канал — админом с правом публикации).")
        return
    if "t.me/+" in target or "joinchat" in target:
        await _send(app, chat_id, "Пригласительные ссылки не поддерживаются: добавьте бота в группу, и он сам предложит её включить. Либо укажите числовой id чата.")
        return
    ref: int | str
    if re.fullmatch(r"-?\d+", target):
        ref = int(target)
    else:
        m = re.search(r"t\.me/([A-Za-z0-9_]+)", target)
        name = m.group(1) if m else target
        if not name.startswith("@"):
            name = "@" + name
        ref = name
    try:
        chat = await app.tg.get_chat(ref)
    except TelegramError as exc:
        await _send(app, chat_id, f"Не нашла чат «{target}»: {exc.description or exc}.\nПроверьте @username или числовой id; для приватной группы бот должен уже быть в ней.")
        return
    ctype = chat.get("type")
    if ctype == "private":
        await _send(app, chat_id, "Это личный чат, его добавлять не нужно.")
        return
    cid = int(chat["id"])
    title = chat.get("title") or str(cid)
    username = chat.get("username")
    try:
        member = await app.tg.get_chat_member(cid, app.tg.bot_id)
        status = member.get("status")
    except TelegramError as exc:
        await _send(app, chat_id, f"Не вижу бота в чате «{title}»: {exc.description or exc}\nСначала добавьте @{app.tg.username} в чат и повторите /add.")
        return
    if status in ("left", "kicked"):
        await _send(app, chat_id, f"Бота нет в чате «{title}». Сначала добавьте @{app.tg.username} в чат, затем повторите /add.")
        return

    if ctype == "channel":
        if cid != app.channel_id:
            await _send(
                app, chat_id,
                f"Это канал «{title}» (id {cid}), а автопостинг настроен только на основной канал "
                f"«{app.db.get_chat(app.channel_id)['title'] if app.db.get_chat(app.channel_id) else app.channel_id}» (id {app.channel_id}). "
                "Чтобы сменить основной канал, поменяйте CHANNEL_ID в .env и перезапустите бота.",
            )
            return
        linked = chat.get("linked_chat_id") or app.discussion_id
        db.ensure_chat(cid, "channel", title, username, linked_chat_id=linked, enabled_if_new=1)
        db.set_chat_enabled(cid, 1)
        disc_title = None
        try:
            dchat = await app.tg.get_chat(linked)
            disc_title = dchat.get("title")
        except TelegramError:
            pass
        db.ensure_chat(linked, "discussion", disc_title, None, linked_chat_id=cid, enabled_if_new=1)
        db.set_chat_enabled(linked, 1)
        await _send(app, chat_id, f"✅ Канал «{title}» и группа обсуждений (id {linked}) добавлены и включены.")
    else:
        kind = "discussion" if cid == app.discussion_id else "group"
        db.ensure_chat(cid, kind, title, username, enabled_if_new=1)
        db.set_chat_enabled(cid, 1)
        kind_ru = KIND_RU.get(kind, kind)
        await _send(app, chat_id, f"✅ Чат «{title}» (id {cid}, {kind_ru}) добавлен и включён. Бот будет общаться там, когда не спит и с учётом кулдауна.")


async def _current_slot(now: int) -> int | None:
    date = local_date_str(now)
    for slot in (1, 2, 3):
        ws, we = window_bounds(date, slot)
        if ws <= now < we:
            return slot
    return None


async def _cmd_testpost(app, chat_id: int, publish: bool) -> None:
    db = app.db
    if publish:
        ch = db.get_chat(app.channel_id)
        if not ch or not ch["enabled"]:
            title = ch["title"] if ch else app.channel_id
            await _send(
                app, chat_id,
                f"🔴 Основной канал «{title}» (id {app.channel_id}) сейчас отключён — публикация не выполнена.\n"
                f"Включите его: /enable {app.channel_id} или /channels. "
                "Чтобы просто посмотреть пример поста без публикации, используйте /testpost.",
            )
            return
    now = now_ts()
    date = local_date_str(now)
    plan_row = db.get_day_plan(date, app.channel_id)
    plan = dict(plan_row) if plan_row else None
    state = get_state(db)
    recent = db.recent_posts(app.channel_id, 6)
    if publish:
        slot = await _current_slot(now)
    else:
        slot = await _current_slot(now)
    await app.tg.send_chat_action(chat_id, "typing")
    try:
        result = await generate_post(
            app.llm, plan=plan, state=state, recent_posts=recent, slot=slot, now=now, test_mode=not publish
        )
    except Exception as exc:
        log.warning("testpost/postnow failed: %s", exc)
        await _send(app, chat_id, f"⚠️ Не получилось сгенерировать пост: {type(exc).__name__}: {str(exc)[:200]}")
        return

    if not result.get("post") or not result.get("text"):
        reason = result.get("reason") or "не захотела"
        prefix = "🧪 Miniko отказалась писать тестовый пост" if not publish else "Miniko решила не публиковать пост сейчас"
        await _send(app, chat_id, f"{prefix}: {reason}")
        return

    text = result["text"].strip()
    if not publish:
        await _send(app, chat_id, "🧪 Тестовый пост (НЕ опубликован):\n\n" + text)
        return

    try:
        ids = await app.tg.send_long_message(app.channel_id, text)
    except TelegramError as exc:
        log.warning("postnow publish failed: %s", exc)
        await _send(app, chat_id, f"⚠️ Не смогла опубликовать пост в канал: {exc}")
        return
    msg_id = ids[0] if ids else None
    posted_at = now_ts()
    db.add_post(app.channel_id, msg_id, date, None, text, posted_at)
    append_diary(db, {"date": date, "time": local_hm(posted_at), "slot": None, "text": truncate(text, 400)})
    await _send(app, chat_id, f"✅ Пост опубликован в канал (message_id {msg_id}, {len(text)} символов).\n\n" + truncate(text, 900))


async def _cmd_memory(app, chat_id: int) -> None:
    db = app.db
    lines = ["💭 Память по чатам:"]
    any_memory = False
    for c in db.list_chats():
        cid = int(c["chat_id"])
        summary = db.get_chat_memory(cid).strip()
        facts = db.get_user_memories(cid)
        total_msgs = db.one("SELECT COUNT(*) AS c FROM messages WHERE chat_id=?", (cid,))["c"]
        if not summary and not facts and not total_msgs:
            continue
        any_memory = True
        unsum = db.count_unsummarized(cid)
        lines.append("")
        lines.append(f"• «{c['title'] or cid}» (id {cid})")
        lines.append(f"  сообщений в истории: {total_msgs}, ждут суммирования: {unsum}")
        if summary:
            lines.append(f"  резюме: {truncate(summary.replace(chr(10), ' '), 350)}")
        else:
            lines.append("  резюме: (пока нет)")
        if facts:
            lines.append(f"  людей в памяти: {len(facts)}")
            for f in facts[:8]:
                lines.append(f"    – {f['display_name'] or f['username'] or f['user_id']} (id {f['user_id']}): {truncate((f['facts'] or '').replace(chr(10), ' '), 140)}")
            if len(facts) > 8:
                lines.append(f"    … и ещё {len(facts) - 8}")
        else:
            lines.append("  людей в памяти: 0")
    if not any_memory:
        lines.append("(пока ничего не запомнено)")
    lines.append("")
    lines.append("Подробнее: /facts <id чата>. Очистить: /forget <id чата>.")
    await _send(app, chat_id, "\n".join(lines))


async def _cmd_facts(app, chat_id: int, arg: str) -> None:
    db = app.db
    if not arg.strip():
        await _send(app, chat_id, "Использование: /facts <id чата>. Список чатов — /chats.")
        return
    cid = await _resolve_chat_id(app, arg)
    if cid is None:
        await _send(app, chat_id, "Не нашла такой чат.")
        return
    row = db.get_chat(cid)
    facts = db.get_user_memories(cid)
    summary = db.get_chat_memory(cid).strip()
    title = row["title"] if row else str(cid)
    if not facts and not summary:
        await _send(app, chat_id, f"О чате «{title}» (id {cid}) пока нет ни резюме, ни фактов.")
        return
    lines = [f"💭 Память чата «{title}» (id {cid}):", ""]
    lines.append("Резюме:")
    lines.append(summary or "(пока нет)")
    lines.append("")
    lines.append("Люди:")
    if not facts:
        lines.append("(фактов пока нет)")
    for f in facts:
        lines.append(f"• {f['display_name'] or f['username'] or 'Без имени'} (id {f['user_id']}): {f['facts'] or '(пусто)'}")
    await _send(app, chat_id, "\n".join(lines))


async def _cmd_forget(app, chat_id: int, arg: str) -> None:
    db = app.db
    if not arg.strip():
        await _send(app, chat_id, "Использование: /forget <id чата>. Будут удалены резюме, факты и сохранённые сообщения этого чата.")
        return
    cid = await _resolve_chat_id(app, arg)
    if cid is None:
        await _send(app, chat_id, "Не нашла такой чат.")
        return
    row = db.get_chat(cid)
    db.clear_chat_memory(cid)
    title = row["title"] if row else str(cid)
    await _send(app, chat_id, f"🧹 Память чата «{title}» (id {cid}) очищена: резюме, факты и история сообщений удалены.")


async def _cmd_stats(app, chat_id: int) -> None:
    db = app.db
    now = now_ts()
    day_start = start_of_local_day_ts(now)
    u_today = db.llm_usage_since(day_start)
    u_week = db.llm_usage_since(now - 7 * 86400)
    u_all = db.llm_usage_since(0)
    posts_total = int(db.one("SELECT COUNT(*) AS c FROM posts")["c"])
    replies_total = db.count_replies_total()
    chats = db.list_chats()
    enabled = sum(1 for c in chats if c["enabled"])
    lines = [
        "📈 Статистика",
        f"Сейчас: {fmt_local(now)}",
        "",
        "Сегодня (с 00:00 GMT+7):",
        f"• LLM-вызовов: {u_today['calls']} (ошибок: {u_today['errors']})",
        f"• Токенов: {u_today['tokens']}",
        f"• Постов по расписанию: {db.count_posts_today(local_date_str(now), app.channel_id)}",
        f"• Ответов в чатах: {db.count_replies_total(day_start)}",
        "",
        "За 7 дней:",
        f"• LLM-вызовов: {u_week['calls']} (ошибок: {u_week['errors']}), токенов: {u_week['tokens']}",
        "",
        "Всего:",
        f"• Постов (включая /postnow): {posts_total}",
        f"• Ответов: {replies_total}",
        f"• LLM-вызовов: {u_all['calls']}, токенов: {u_all['tokens']}",
        f"• Чатов включено: {enabled} из {len(chats)}",
    ]
    await _send(app, chat_id, "\n".join(lines))


async def handle_callback(app, cq: dict) -> None:
    cq_id = cq.get("id") or ""
    sender_id = int((cq.get("from") or {}).get("id") or 0)
    if sender_id != int(app.owner_id):
        await app.tg.answer_callback_query(cq_id, "Недоступно")
        return
    data = cq.get("data") or ""
    db = app.db
    if data.startswith("toggle:") or data.startswith("chats_toggle:") or data.startswith("channels_toggle:"):
        is_channels = data.startswith("channels_toggle:")
        is_list = data.startswith("chats_toggle:")
        prefix = "channels_toggle:" if is_channels else ("chats_toggle:" if is_list else "toggle:")
        try:
            cid = int(data[len(prefix):])
        except ValueError:
            await app.tg.answer_callback_query(cq_id, "Ошибка кнопки")
            return
        row = db.get_chat(cid)
        if not row:
            await app.tg.answer_callback_query(cq_id, "Чат не найден")
            return
        new_value = 0 if row["enabled"] else 1
        is_main_channel = row["kind"] == "channel" and int(cid) == int(app.channel_id)
        if new_value == 1 and row["kind"] == "channel" and not is_main_channel:
            await app.tg.answer_callback_query(cq_id, "Автопостинг идёт только в основной канал")
            return
        db.set_chat_enabled(cid, new_value)
        if is_main_channel:
            status_text = (
                "🟢 Канал включён — посты публикуются"
                if new_value
                else "🔴 Канал отключён — посты не публикуются"
            )
        else:
            status_text = "🟢 Включено" if new_value else "🔴 Выключено"
        await app.tg.answer_callback_query(cq_id, status_text)
        message = cq.get("message") or {}
        msg_chat = (message.get("chat") or {}).get("id")
        msg_id = message.get("message_id")
        if msg_chat is not None and msg_id is not None:
            if is_channels:
                markup = channels_markup(db, app.channel_id)
            elif is_list:
                markup = chats_markup(db)
            else:
                markup = single_toggle_markup(cid, new_value)
            try:
                await app.tg.edit_message_reply_markup(int(msg_chat), int(msg_id), markup)
            except TelegramError as exc:
                log.warning("editMessageReplyMarkup failed: %s", exc)
    else:
        await app.tg.answer_callback_query(cq_id, "Неизвестная кнопка")
