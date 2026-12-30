"""Настройки бота Miniko. Секреты берутся из .env (см. .env.example)."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


_load_env(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


# --- Секреты и идентификаторы ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
OWNER_ID = _int("OWNER_ID", 0)
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "egerhd").strip().lower()
BOT_USERNAME_FALLBACK = os.getenv("BOT_USERNAME", "Minikowobot").strip().lstrip("@")
CHANNEL_ID = _int("CHANNEL_ID", -1006006054934)
DISCUSSION_CHAT_ID = _int("DISCUSSION_CHAT_ID", -1005660411275)
CHANNEL_TITLE_FALLBACK = os.getenv("CHANNEL_TITLE", "Miniko")
CHANNEL_USERNAME_FALLBACK = os.getenv("CHANNEL_USERNAME", "minikowochanel").strip().lstrip("@")

# --- Время (фиксированный GMT+7, без перехода на летнее время) ---
TZ_OFFSET_HOURS = _int("TZ_OFFSET_HOURS", 7)
TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS), f"GMT+{TZ_OFFSET_HOURS}")

# Окна публикаций в минутах от полуночи по местному времени:
# 08:00–10:00, 14:00–17:00, 18:00–20:00.
WINDOWS_MIN: list[tuple[int, int]] = [(8 * 60, 10 * 60), (14 * 60, 17 * 60), (18 * 60, 20 * 60)]
WAKE_MINUTE = 8 * 60  # бот просыпается в 08:00
SLOT_NAMES = {1: "утро", 2: "день", 3: "вечер"}
WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def now_ts() -> int:
    return int(time.time())


def local_dt(ts: float | int | None = None) -> datetime:
    return datetime.fromtimestamp(now_ts() if ts is None else ts, TZ)


def local_date_str(ts: float | int | None = None) -> str:
    return local_dt(ts).date().isoformat()


def local_hm(ts: float | int | None = None) -> str:
    return local_dt(ts).strftime("%H:%M")


def minutes_to_hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def ts_local(date_str: str, hhmm: str) -> int:
    """Локальное (GMT+7) время date_str + hhmm -> unix timestamp."""
    dt = datetime.strptime(f"{date_str} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    return int(dt.timestamp())


def window_bounds(date_str: str, slot: int) -> tuple[int, int]:
    start_min, end_min = WINDOWS_MIN[slot - 1]
    return ts_local(date_str, minutes_to_hm(start_min)), ts_local(date_str, minutes_to_hm(end_min))


def window_label(slot: int) -> str:
    start_min, end_min = WINDOWS_MIN[slot - 1]
    return f"{minutes_to_hm(start_min)}–{minutes_to_hm(end_min)}"


def weekday_ru(ts: float | int | None = None) -> str:
    return WEEKDAYS_RU[local_dt(ts).weekday()]


def fmt_local(ts: float | int | None = None) -> str:
    dt = local_dt(ts)
    return f"{dt.strftime('%Y-%m-%d %H:%M')} (GMT+{TZ_OFFSET_HOURS})"


def start_of_local_day_ts(ts: float | int | None = None) -> int:
    return ts_local(local_date_str(ts), "00:00")


# --- Модель ---
GEMINI_MODELS = [
    m.strip()
    for m in os.getenv("GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3-flash-preview").split(",")
    if m.strip()
]
LLM_TIMEOUT_SECONDS = _int("LLM_TIMEOUT_SECONDS", 90)

# --- Поведение ---
# Доля «фоновых» сообщений в группах, которые передаются на оценку LLM (0..1).
# 1.0 (по умолчанию) — оцениваются ВСЕ сообщения: Miniko сама решает, где уместно ответить.
# Прямые обращения и комментарии в чате канала обрабатываются всегда (с учётом кулдауна).
AMBIENT_EVAL_PROB = _float("AMBIENT_EVAL_PROB", 1.0)
REPLY_COOLDOWN_SECONDS = _int("REPLY_COOLDOWN_SECONDS", 20)
MAX_REPLIES_PER_HOUR = _int("MAX_REPLIES_PER_HOUR", 60)
CONTEXT_MESSAGES = _int("CONTEXT_MESSAGES", 30)
MESSAGE_MAX_AGE_SECONDS = _int("MESSAGE_MAX_AGE_SECONDS", 600)
MAX_SLOT_ATTEMPTS = _int("MAX_SLOT_ATTEMPTS", 2)

# Память
SUMMARY_EVERY = _int("SUMMARY_EVERY", 30)
SUMMARY_MIN_MESSAGES = _int("SUMMARY_MIN_MESSAGES", 10)
SUMMARY_MAX_AGE_SECONDS = _int("SUMMARY_MAX_AGE_SECONDS", 3 * 3600)
SUMMARY_BATCH_LIMIT = _int("SUMMARY_BATCH_LIMIT", 120)

# Имена, по которым бот понимает, что к нему обратились в группе.
PERSONA_ALIASES = [
    a.strip().lower()
    for a in os.getenv("PERSONA_ALIASES", "miniko,мнико,minikowobot,минико,миника,mniko").split(",")
    if a.strip()
]

# --- Пути ---
# По умолчанию всё лежит рядом со скриптами (как на ПК). На хостинге (BotHost и др.)
# платформа задаёт DATA_DIR=/app/data (постоянный том) — тогда база, промпт и логи
# автоматически хранятся там и переживают передеплой. Можно переопределить явно:
# MINIKO_DATA_DIR, MINIKO_PROMPT_PATH, MINIKO_LOG_DIR.
def _path_env(name: str, default: Path) -> Path:
    raw = os.getenv(name, "").strip()
    return Path(raw) if raw else default


_platform_data_dir = os.getenv("DATA_DIR", "").strip()
_custom_data_dir = bool(_platform_data_dir or os.getenv("MINIKO_DATA_DIR", "").strip())
DATA_DIR = _path_env(
    "MINIKO_DATA_DIR",
    Path(_platform_data_dir) if _platform_data_dir else BASE_DIR / "data",
)
DB_PATH = DATA_DIR / "miniko.sqlite3"
BUNDLED_PROMPT_PATH = BASE_DIR / "prompts" / "persona.md"
PROMPT_PATH = _path_env(
    "MINIKO_PROMPT_PATH",
    DATA_DIR / "persona.md" if _custom_data_dir else BUNDLED_PROMPT_PATH,
)
LOG_DIR = _path_env("MINIKO_LOG_DIR", DATA_DIR / "logs" if _custom_data_dir else BASE_DIR / "logs")
SINGLE_INSTANCE_PORT = _int("SINGLE_INSTANCE_PORT", 49731)

DEFAULT_PERSONA = (
    "Ты — Miniko. Ты ведёшь свой Telegram-канал «Miniko» и общаешься с читателями "
    "в комментариях и чатах. У тебя живой характер, свои мысли, настроение и планы."
)
