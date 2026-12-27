"""
Telegram Lecture Reminder Bot (v2).
Асинхронный Telegram-бот с автосинхронизацией расписания ИРНИТУ (istu.edu),
хранилищем SQLite, гибкими настройками на уровне чатов и фоновым планировщиком.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application

from handlers import post_init, register_handlers
from istu_parser import IstuScheduleParser
from scheduler_service import (
    AUTO_SYNC_INTERVAL_SECONDS,
    dispatch_due_reminders_job,
    sync_all_linked_groups_job,
)
from storage import ScheduleStorage

BASE_DIR = Path(__file__).resolve().parent

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)


def parse_default_reminder_minutes(raw: str) -> list[int]:
    """Разбирает REMINDER_MINUTES из .env (например '15' или '15,0')."""
    values: list[int] = []
    for chunk in (raw or "").split(","):
        part = chunk.strip()
        if not part:
            continue
        try:
            minutes = int(part)
        except ValueError:
            logger.warning("Некорректное значение REMINDER_MINUTES=%r, игнорирую", part)
            continue
        if 0 <= minutes <= 1440 and minutes not in values:
            values.append(minutes)
    if not values:
        return [15]
    return sorted(values, reverse=True)[:3]


def resolve_db_path(raw_path: str) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else BASE_DIR / path


async def post_shutdown(app: Application) -> None:
    """Корректно закрывает HTTP-клиент парсера и соединение с SQLite."""
    parser: IstuScheduleParser | None = app.bot_data.get("parser")
    if parser is not None:
        await parser.aclose()

    storage: ScheduleStorage | None = app.bot_data.get("storage")
    if storage is not None:
        storage.close()


def main() -> None:
    load_dotenv()

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token or bot_token == "your-telegram-bot-token-here":
        logger.error("BOT_TOKEN не задан! Проверьте файл .env.")
        return

    timezone_name = os.getenv("TIMEZONE", "Asia/Irkutsk").strip() or "Asia/Irkutsk"
    default_leads = parse_default_reminder_minutes(os.getenv("REMINDER_MINUTES", "15"))
    db_path = resolve_db_path(os.getenv("DB_PATH", "schedule.db").strip() or "schedule.db")
    legacy_schedule_file = BASE_DIR / "schedule.json"

    storage = ScheduleStorage(
        db_path=db_path,
        default_timezone=timezone_name,
        default_reminder_minutes=default_leads,
    )
    storage.init_db()

    migrated = storage.migrate_from_json_if_needed(legacy_schedule_file)
    if migrated:
        logger.info("Из legacy schedule.json перенесено ручных лекций: %d", migrated)

    parser = IstuScheduleParser()

    app = (
        Application.builder()
        .token(bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data["storage"] = storage
    app.bot_data["parser"] = parser

    register_handlers(app)

    if app.job_queue is None:
        raise RuntimeError(
            "JobQueue недоступна. Установите пакет python-telegram-bot[job-queue]."
        )

    app.job_queue.run_repeating(
        dispatch_due_reminders_job,
        interval=30,
        first=5,
        name="dispatch_due_reminders",
    )
    app.job_queue.run_repeating(
        sync_all_linked_groups_job,
        interval=AUTO_SYNC_INTERVAL_SECONDS,
        first=30,
        name="sync_linked_groups",
    )

    logger.info(
        "Bot v2 started! DB: %s | Default TZ: %s | Default lead(s): %s",
        db_path,
        timezone_name,
        default_leads,
    )
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
