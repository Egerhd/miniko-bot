"""SQLite-хранилище: настройки, чаты, сообщения, память, планы и посты."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from config import DB_PATH, CHANNEL_ID, DISCUSSION_CHAT_ID, now_ts

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                 -- channel | discussion | group
    title TEXT,
    username TEXT,
    enabled INTEGER NOT NULL DEFAULT 0,
    linked_chat_id INTEGER,
    added_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER,
    username TEXT,
    display_name TEXT,
    is_bot INTEGER NOT NULL DEFAULT 0,
    is_channel_post INTEGER NOT NULL DEFAULT 0,
    text TEXT,
    reply_to_message_id INTEGER,
    reply_to_user_id INTEGER,
    reply_to_text TEXT,
    thread_id INTEGER,
    created_at INTEGER NOT NULL,
    summarized INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_unsum ON messages(chat_id, summarized, id);

CREATE TABLE IF NOT EXISTS chat_memory (
    chat_id INTEGER PRIMARY KEY,
    summary TEXT NOT NULL DEFAULT '',
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS user_memory (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT,
    username TEXT,
    facts TEXT NOT NULL DEFAULT '',
    updated_at INTEGER,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS day_plans (
    date TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    mood TEXT,
    energy INTEGER,
    plans TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (date, channel_id)
);

CREATE TABLE IF NOT EXISTS post_slots (
    date TEXT NOT NULL,
    slot INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    planned_at INTEGER,
    action TEXT NOT NULL DEFAULT 'skip',      -- post | skip
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | posted | skipped | missed | failed
    post_message_id INTEGER,
    post_text TEXT,
    decided_at INTEGER,
    posted_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, slot, channel_id)
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    message_id INTEGER,
    date TEXT,
    slot INTEGER,
    text TEXT,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    task TEXT,
    model TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thoughts_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_ts ON llm_usage(ts);

CREATE TABLE IF NOT EXISTS replies_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_message_id INTEGER,
    bot_message_id INTEGER,
    ts INTEGER NOT NULL,
    text TEXT
);
CREATE INDEX IF NOT EXISTS idx_replies_chat_ts ON replies_log(chat_id, ts);

-- Личка /meow: личный промпт человека (до 1000 символов) и его диалог с ботом.
CREATE TABLE IF NOT EXISTS dm_profiles (
    user_id INTEGER PRIMARY KEY,
    prompt TEXT NOT NULL DEFAULT '',
    epoch INTEGER NOT NULL DEFAULT 0,           -- увеличивается при смене промпта (новый диалог)
    awaiting_prompt INTEGER NOT NULL DEFAULT 0, -- ждём промпт следующим сообщением
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS dm_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL,                         -- user | assistant
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dm_messages_user_ts ON dm_messages(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_dm_messages_user_epoch ON dm_messages(user_id, epoch, id);

-- Связь с разработчиком /egh: переданные сообщения (для лимита и истории).
CREATE TABLE IF NOT EXISTS dev_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    text TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dev_reports_user_ts ON dev_reports(user_id, created_at);
"""


class Database:
    def __init__(self, path: Path | str = DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # --- низкоуровневые хелперы ---
    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, tuple(params))
        self.conn.commit()
        return cur

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass

    # --- kv ---
    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # --- чаты ---
    def ensure_chat(
        self,
        chat_id: int,
        kind: str,
        title: str | None = None,
        username: str | None = None,
        linked_chat_id: int | None = None,
        enabled_if_new: int = 0,
    ) -> sqlite3.Row:
        """Создаёт запись чата, не меняя enabled у уже существующей; обновляет название."""
        existing = self.one("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if existing is None:
            self.execute(
                "INSERT INTO chats(chat_id, kind, title, username, enabled, linked_chat_id, added_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (chat_id, kind, title, username, enabled_if_new, linked_chat_id, now_ts()),
            )
        else:
            self.execute(
                "UPDATE chats SET kind=?, title=COALESCE(?, title), username=COALESCE(?, username), "
                "linked_chat_id=COALESCE(?, linked_chat_id) WHERE chat_id=?",
                (kind, title, username, linked_chat_id, chat_id),
            )
        return self.get_chat(chat_id)  # type: ignore[return-value]

    def get_chat(self, chat_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM chats WHERE chat_id=?", (chat_id,))

    def list_chats(self) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM chats ORDER BY CASE kind WHEN 'channel' THEN 0 WHEN 'discussion' THEN 1 ELSE 2 END, title"
        )

    def set_chat_enabled(self, chat_id: int, enabled: int) -> None:
        self.execute("UPDATE chats SET enabled=? WHERE chat_id=?", (1 if enabled else 0, chat_id))

    def enabled_group_chats(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM chats WHERE kind IN ('group','discussion') AND enabled=1")

    # --- сообщения ---
    def add_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        user_id: int | None,
        username: str | None,
        display_name: str | None,
        is_bot: int = 0,
        is_channel_post: int = 0,
        text: str,
        reply_to_message_id: int | None = None,
        reply_to_user_id: int | None = None,
        reply_to_text: str | None = None,
        thread_id: int | None = None,
        created_at: int | None = None,
        summarized: int = 0,
    ) -> bool:
        created_at = int(time.time()) if created_at is None else int(created_at)
        cur = self.execute(
            "INSERT OR IGNORE INTO messages("
            "chat_id, message_id, user_id, username, display_name, is_bot, is_channel_post, text, "
            "reply_to_message_id, reply_to_user_id, reply_to_text, thread_id, created_at, summarized"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                chat_id,
                message_id,
                user_id,
                username,
                display_name,
                1 if is_bot else 0,
                1 if is_channel_post else 0,
                text,
                reply_to_message_id,
                reply_to_user_id,
                reply_to_text,
                thread_id,
                created_at,
                1 if summarized else 0,
            ),
        )
        return cur.rowcount > 0

    def recent_messages(self, chat_id: int, limit: int = 30, before_db_id: int | None = None) -> list[sqlite3.Row]:
        if before_db_id is None:
            rows = self.q(
                "SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?", (chat_id, limit)
            )
        else:
            rows = self.q(
                "SELECT * FROM messages WHERE chat_id=? AND id < ? ORDER BY id DESC LIMIT ?",
                (chat_id, before_db_id, limit),
            )
        return list(reversed(rows))

    def latest_channel_post(self, chat_id: int) -> sqlite3.Row | None:
        return self.one(
            "SELECT * FROM messages WHERE chat_id=? AND is_channel_post=1 ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )

    def count_unsummarized(self, chat_id: int) -> int:
        row = self.one(
            "SELECT COUNT(*) AS c FROM messages WHERE chat_id=? AND summarized=0 AND is_channel_post=0",
            (chat_id,),
        )
        return int(row["c"]) if row else 0

    def oldest_unsummarized_ts(self, chat_id: int) -> int | None:
        row = self.one(
            "SELECT MIN(created_at) AS ts FROM messages WHERE chat_id=? AND summarized=0 AND is_channel_post=0",
            (chat_id,),
        )
        return int(row["ts"]) if row and row["ts"] is not None else None

    def unsummarized_messages(self, chat_id: int, limit: int = 120) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM messages WHERE chat_id=? AND summarized=0 AND is_channel_post=0 ORDER BY id ASC LIMIT ?",
            (chat_id, limit),
        )

    def mark_summarized(self, ids: list[int]) -> None:
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        self.execute(f"UPDATE messages SET summarized=1 WHERE id IN ({placeholders})", ids)

    # --- память ---
    def get_chat_memory(self, chat_id: int) -> str:
        row = self.one("SELECT summary FROM chat_memory WHERE chat_id=?", (chat_id,))
        return row["summary"] if row else ""

    def set_chat_memory(self, chat_id: int, summary: str) -> None:
        self.execute(
            "INSERT INTO chat_memory(chat_id, summary, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET summary=excluded.summary, updated_at=excluded.updated_at",
            (chat_id, summary, now_ts()),
        )

    def upsert_user_memory(
        self, chat_id: int, user_id: int, display_name: str | None, username: str | None, facts: str
    ) -> None:
        self.execute(
            "INSERT INTO user_memory(chat_id, user_id, display_name, username, facts, updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id, user_id) DO UPDATE SET "
            "display_name=COALESCE(excluded.display_name, user_memory.display_name), "
            "username=COALESCE(excluded.username, user_memory.username), "
            "facts=excluded.facts, updated_at=excluded.updated_at",
            (chat_id, user_id, display_name, username, facts, now_ts()),
        )

    def get_user_memories(self, chat_id: int, user_ids: list[int] | None = None) -> list[sqlite3.Row]:
        if user_ids:
            placeholders = ",".join("?" for _ in user_ids)
            return self.q(
                f"SELECT * FROM user_memory WHERE chat_id=? AND user_id IN ({placeholders}) ORDER BY user_id",
                [chat_id, *user_ids],
            )
        return self.q("SELECT * FROM user_memory WHERE chat_id=? ORDER BY user_id", (chat_id,))

    def clear_chat_memory(self, chat_id: int) -> None:
        self.execute("DELETE FROM chat_memory WHERE chat_id=?", (chat_id,))
        self.execute("DELETE FROM user_memory WHERE chat_id=?", (chat_id,))
        self.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))

    # --- планы и слоты ---
    def get_day_plan(self, date: str, channel_id: int = CHANNEL_ID) -> sqlite3.Row | None:
        return self.one("SELECT * FROM day_plans WHERE date=? AND channel_id=?", (date, channel_id))

    def save_day_plan(
        self, date: str, channel_id: int, mood: str, energy: int, plans: str, created_at: int
    ) -> None:
        self.execute(
            "INSERT INTO day_plans(date, channel_id, mood, energy, plans, created_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(date, channel_id) DO UPDATE SET mood=excluded.mood, energy=excluded.energy, "
            "plans=excluded.plans, created_at=excluded.created_at",
            (date, channel_id, mood, energy, plans, created_at),
        )

    def save_slot(
        self,
        *,
        date: str,
        slot: int,
        channel_id: int,
        window_start: int,
        window_end: int,
        planned_at: int | None,
        action: str,
        status: str,
        decided_at: int | None = None,
    ) -> None:
        self.execute(
            "INSERT INTO post_slots(date, slot, channel_id, window_start, window_end, planned_at, action, status, decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(date, slot, channel_id) DO UPDATE SET "
            "window_start=excluded.window_start, window_end=excluded.window_end, planned_at=excluded.planned_at, "
            "action=excluded.action, status=excluded.status, decided_at=excluded.decided_at",
            (date, slot, channel_id, window_start, window_end, planned_at, action, status, decided_at),
        )

    def get_slots(self, date: str, channel_id: int = CHANNEL_ID) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM post_slots WHERE date=? AND channel_id=? ORDER BY slot", (date, channel_id)
        )

    def get_slot(self, date: str, slot: int, channel_id: int = CHANNEL_ID) -> sqlite3.Row | None:
        return self.one(
            "SELECT * FROM post_slots WHERE date=? AND slot=? AND channel_id=?", (date, slot, channel_id)
        )

    def pending_slots(self, date: str, channel_id: int = CHANNEL_ID) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM post_slots WHERE date=? AND channel_id=? AND status='pending' ORDER BY slot",
            (date, channel_id),
        )

    def due_slots(self, now: int, channel_id: int = CHANNEL_ID, limit: int = 5) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM post_slots WHERE status='pending' AND action='post' AND channel_id=? "
            "AND planned_at IS NOT NULL AND planned_at <= ? ORDER BY planned_at ASC LIMIT ?",
            (channel_id, now, limit),
        )

    def update_slot(self, date: str, slot: int, channel_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.execute(
            f"UPDATE post_slots SET {cols} WHERE date=? AND slot=? AND channel_id=?",
            [*fields.values(), date, slot, channel_id],
        )

    def skip_pending_slots(self, date: str, channel_id: int, now: int) -> int:
        cur = self.execute(
            "UPDATE post_slots SET action='skip', status='skipped', decided_at=? "
            "WHERE date=? AND channel_id=? AND status='pending'",
            (now, date, channel_id),
        )
        return cur.rowcount

    # --- посты ---
    def add_post(
        self, channel_id: int, message_id: int | None, date: str | None, slot: int | None, text: str, created_at: int
    ) -> None:
        self.execute(
            "INSERT INTO posts(channel_id, message_id, date, slot, text, created_at) VALUES(?,?,?,?,?,?)",
            (channel_id, message_id, date, slot, text, created_at),
        )

    def recent_posts(self, channel_id: int = CHANNEL_ID, limit: int = 6) -> list[sqlite3.Row]:
        rows = self.q(
            "SELECT * FROM posts WHERE channel_id=? ORDER BY id DESC LIMIT ?", (channel_id, limit)
        )
        return list(reversed(rows))

    def count_posts_today(self, date: str, channel_id: int = CHANNEL_ID) -> int:
        row = self.one(
            "SELECT COUNT(*) AS c FROM post_slots WHERE date=? AND channel_id=? AND status='posted'",
            (date, channel_id),
        )
        return int(row["c"]) if row else 0

    # --- ответы ---
    def last_reply_ts(self, chat_id: int) -> int:
        row = self.one("SELECT MAX(ts) AS ts FROM replies_log WHERE chat_id=?", (chat_id,))
        return int(row["ts"]) if row and row["ts"] is not None else 0

    def count_replies_since(self, chat_id: int, since_ts: int) -> int:
        row = self.one(
            "SELECT COUNT(*) AS c FROM replies_log WHERE chat_id=? AND ts>=?", (chat_id, since_ts)
        )
        return int(row["c"]) if row else 0

    def count_replies_total(self, since_ts: int | None = None) -> int:
        if since_ts is None:
            row = self.one("SELECT COUNT(*) AS c FROM replies_log")
        else:
            row = self.one("SELECT COUNT(*) AS c FROM replies_log WHERE ts>=?", (since_ts,))
        return int(row["c"]) if row else 0

    def add_reply_log(self, chat_id: int, user_message_id: int | None, bot_message_id: int | None, ts: int, text: str) -> None:
        self.execute(
            "INSERT INTO replies_log(chat_id, user_message_id, bot_message_id, ts, text) VALUES(?,?,?,?,?)",
            (chat_id, user_message_id, bot_message_id, ts, text),
        )

    # --- личка /meow ---
    def get_dm_profile(self, user_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM dm_profiles WHERE user_id=?", (user_id,))

    def set_dm_prompt(self, user_id: int, prompt: str) -> None:
        now = now_ts()
        row = self.get_dm_profile(user_id)
        if row is None:
            self.execute(
                "INSERT INTO dm_profiles(user_id, prompt, epoch, awaiting_prompt, updated_at) VALUES(?,?,1,0,?)",
                (user_id, prompt, now),
            )
        else:
            self.execute(
                "UPDATE dm_profiles SET prompt=?, epoch=epoch+1, awaiting_prompt=0, updated_at=? WHERE user_id=?",
                (prompt, now, user_id),
            )

    def set_dm_awaiting(self, user_id: int, awaiting: bool) -> None:
        now = now_ts()
        self.execute(
            "INSERT INTO dm_profiles(user_id, prompt, epoch, awaiting_prompt, updated_at) VALUES(?, '', 0, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET awaiting_prompt=excluded.awaiting_prompt, updated_at=excluded.updated_at",
            (user_id, 1 if awaiting else 0, now),
        )

    def clear_dm_profile(self, user_id: int) -> None:
        self.execute("DELETE FROM dm_profiles WHERE user_id=?", (user_id,))

    def add_dm_message(self, user_id: int, epoch: int, role: str, text: str, created_at: int | None = None) -> None:
        created_at = now_ts() if created_at is None else int(created_at)
        self.execute(
            "INSERT INTO dm_messages(user_id, epoch, role, text, created_at) VALUES(?,?,?,?,?)",
            (user_id, int(epoch), role, text, created_at),
        )

    def get_dm_history(self, user_id: int, epoch: int, limit: int = 10) -> list[sqlite3.Row]:
        rows = self.q(
            "SELECT * FROM dm_messages WHERE user_id=? AND epoch=? ORDER BY id DESC LIMIT ?",
            (user_id, int(epoch), int(limit)),
        )
        return list(reversed(rows))

    def count_dm_user_messages_since(self, user_id: int, since_ts: int) -> int:
        row = self.one(
            "SELECT COUNT(*) AS c FROM dm_messages WHERE user_id=? AND role='user' AND created_at>=?",
            (user_id, int(since_ts)),
        )
        return int(row["c"]) if row else 0

    def oldest_dm_user_message_since(self, user_id: int, since_ts: int) -> int | None:
        row = self.one(
            "SELECT MIN(created_at) AS ts FROM dm_messages WHERE user_id=? AND role='user' AND created_at>=?",
            (user_id, int(since_ts)),
        )
        if row and row["ts"] is not None:
            return int(row["ts"])
        return None

    # --- связь с разработчиком /egh ---
    def add_dev_report(
        self,
        *,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        text: str,
        delivered: int,
        created_at: int | None = None,
    ) -> None:
        created_at = now_ts() if created_at is None else int(created_at)
        self.execute(
            "INSERT INTO dev_reports(user_id, chat_id, message_id, text, delivered, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (int(user_id), int(chat_id), message_id, text, 1 if delivered else 0, created_at),
        )

    def count_dev_reports_since(self, user_id: int, since_ts: int) -> int:
        row = self.one(
            "SELECT COUNT(*) AS c FROM dev_reports WHERE user_id=? AND delivered=1 AND created_at>=?",
            (int(user_id), int(since_ts)),
        )
        return int(row["c"]) if row else 0

    def oldest_dev_report_since(self, user_id: int, since_ts: int) -> int | None:
        row = self.one(
            "SELECT MIN(created_at) AS ts FROM dev_reports WHERE user_id=? AND delivered=1 AND created_at>=?",
            (int(user_id), int(since_ts)),
        )
        if row and row["ts"] is not None:
            return int(row["ts"])
        return None

    # --- расход LLM ---
    def log_llm_usage(
        self,
        *,
        task: str,
        model: str,
        prompt_tokens: int = 0,
        output_tokens: int = 0,
        thoughts_tokens: int = 0,
        total_tokens: int = 0,
        ok: int = 1,
        error: str | None = None,
    ) -> None:
        try:
            self.execute(
                "INSERT INTO llm_usage(ts, task, model, prompt_tokens, output_tokens, thoughts_tokens, total_tokens, ok, error) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (now_ts(), task, model, prompt_tokens, output_tokens, thoughts_tokens, total_tokens, ok, (error or "")[:500]),
            )
        except Exception:
            pass

    def llm_usage_since(self, since_ts: int) -> dict[str, int]:
        row = self.one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
            "COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) AS errors "
            "FROM llm_usage WHERE ts>=?",
            (since_ts,),
        )
        return {
            "calls": int(row["calls"]) if row else 0,
            "tokens": int(row["tokens"]) if row else 0,
            "errors": int(row["errors"]) if row else 0,
        }


def seed_primary_chats(
    db: Database,
    channel_title: str | None = None,
    channel_username: str | None = None,
    discussion_id: int | None = None,
    discussion_title: str | None = None,
) -> None:
    """Гарантирует наличие основного канала и привязанной группы обсуждений."""
    db.ensure_chat(
        CHANNEL_ID,
        "channel",
        title=channel_title or "Miniko",
        username=channel_username or "minikowochanel",
        linked_chat_id=discussion_id or DISCUSSION_CHAT_ID,
        enabled_if_new=1,
    )
    db.ensure_chat(
        discussion_id or DISCUSSION_CHAT_ID,
        "discussion",
        title=discussion_title,
        linked_chat_id=CHANNEL_ID,
        enabled_if_new=1,
    )
