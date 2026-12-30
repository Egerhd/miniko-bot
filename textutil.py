"""Вспомогательные функции для текста."""
from __future__ import annotations

import json
import re


def clean_llm_text(text: str) -> str:
    """Убирает случайную Markdown-разметку, чтобы Telegram не показывал сырые символы."""
    if not text:
        return ""
    t = str(text).replace("\r\n", "\n").strip()
    # Снимаем внешние ```-обёртки, если модель всё-таки их добавила.
    if t.startswith("```"):
        lines = t.split("\n")
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    t = t.replace("**", "").replace("__", "")
    # Заголовки Markdown в начале строки.
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", t)
    t = re.sub(r"`([^`\n]+)`", r"\1", t)
    return t.strip()


def split_text(text: str, limit: int = 4000) -> list[str]:
    """Режет длинный текст на куски <= limit, по возможности по абзацам/строкам/пробелам."""
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        part = text[:cut].rstrip()
        if part:
            chunks.append(part)
        text = text[cut:].lstrip()
    if text.strip():
        chunks.append(text.strip())
    return chunks


def parse_json_loose(text: str):
    """Достаёт JSON-объект из ответа модели, даже если вокруг есть текст или ```."""
    if not text:
        raise ValueError("empty JSON text")
    t = str(text).strip()
    if t.startswith("```"):
        lines = t.split("\n")
        lines = lines[1:] if lines else lines
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    start = t.find("{")
    if start == -1:
        raise ValueError("no JSON object found")
    try:
        obj, _ = json.JSONDecoder().raw_decode(t[start:])
        return obj
    except Exception as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "да", "верно"):
            return True
        if v in ("false", "0", "no", "нет", "неверно", ""):
            return False
    return default


def safe_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
