"""Консистентный снимок базы Miniko (+ копия промпта персоны) для бэкапа или переноса.

Использует online backup API SQLite: безопасно запускать и при работающем, и при
остановленном боте; исходная база не изменяется. Готовый снимок можно положить
в папку data на BotHost (см. BOTHOST.md).

Запуск:
    .venv\\Scripts\\python.exe backup_db.py [папка_назначения]

По умолчанию снимок сохраняется в backups\\ГГГГММДД-ЧЧММСС\\ (miniko.sqlite3 + persona.md).
"""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from config import BASE_DIR, DB_PATH, PROMPT_PATH


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].strip():
        out_dir = Path(sys.argv[1]).expanduser().resolve()
    else:
        out_dir = BASE_DIR / "backups" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    if not DB_PATH.exists():
        print(f"База не найдена: {DB_PATH}")
        return 1
    dst_path = out_dir / "miniko.sqlite3"
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(dst_path) + suffix)
        if p.exists():
            p.unlink()

    # mode=ro: снимок не меняет рабочую базу; backup API корректно читает WAL.
    src = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
        dst.commit()
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [
            r[0]
            for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        print("integrity_check:", integrity)
        print("tables:", ", ".join(tables))
        total = 0
        for t in tables:
            n = dst.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            total += n
            print(f"  {t}: {n}")
        print("total_rows:", total)
        if "kv" in tables:
            for k, v in dst.execute("SELECT key, substr(value, 1, 80) FROM kv ORDER BY key"):
                if k in ("paused", "sleep_until"):
                    print(f"kv[{k}] = {v}")
        if "dev_reports" in tables:
            print("dev_reports:", dst.execute("SELECT COUNT(*) FROM dev_reports").fetchone()[0])
    finally:
        dst.close()
        src.close()

    # Снимок должен быть одним файлом: переводим копию в обычный журнал (без -wal).
    chk = sqlite3.connect(str(dst_path))
    try:
        chk.execute("PRAGMA journal_mode=DELETE")
        chk.commit()
    finally:
        chk.close()

    print("backup:", dst_path, dst_path.stat().st_size, "bytes", sha256(dst_path))

    prompt_src = PROMPT_PATH if PROMPT_PATH.exists() else BASE_DIR / "prompts" / "persona.md"
    if prompt_src.exists():
        prompt_dst = out_dir / "persona.md"
        shutil.copyfile(prompt_src, prompt_dst)
        print("prompt:", prompt_dst, prompt_dst.stat().st_size, "bytes", sha256(prompt_dst))
    else:
        print("prompt: файл не найден — пропущено")
    return 0 if integrity == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
