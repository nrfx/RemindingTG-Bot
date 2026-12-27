"""IRNITU academic calendar utilities, timezone helpers, and safe Telegram sending."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

from models import normalize_time_str

if TYPE_CHECKING:
    from storage import ScheduleStorage

logger = logging.getLogger(__name__)


def academic_week_number(target_date: date) -> int:
    """Return the IRNITU academic week number (1-based).

    The Monday of the week containing September 1 starts week 1 (odd).
    Late-August days in that same week belong to week 1 of the new academic year.
    """
    september_first_this_year = date(target_date.year, 9, 1)
    first_week_monday_this_year = (
        september_first_this_year
        - timedelta(days=september_first_this_year.weekday())
    )

    if target_date >= first_week_monday_this_year:
        first_week_monday = first_week_monday_this_year
    else:
        september_first_prev_year = date(target_date.year - 1, 9, 1)
        first_week_monday = (
            september_first_prev_year
            - timedelta(days=september_first_prev_year.weekday())
        )

    return ((target_date - first_week_monday).days // 7) + 1


def is_even_academic_week(target_date: date) -> bool:
    """Return True if target_date falls in an even IRNITU academic week."""
    return academic_week_number(target_date) % 2 == 0


def ptb_weekday(d: date | datetime) -> int:
    """Convert Python weekday (Mon=0..Sun=6) to PTB JobQueue weekday (Sun=0..Sat=6)."""
    return (d.weekday() + 1) % 7


def week_monday_for(d: date) -> date:
    """Return the Monday date of the week containing d."""
    return d - timedelta(days=d.weekday())


def format_week_header(d: date) -> str:
    """Format an HTML header describing the IRNITU academic week number and parity."""
    n = academic_week_number(d)
    is_even = n % 2 == 0
    return f"📆 <b>{n}-я учебная неделя</b> — {'чётная' if is_even else 'нечётная'}"


def resolve_timezone(tz_name: str, fallback: str = "Asia/Irkutsk") -> ZoneInfo:
    """Resolve an IANA timezone name, falling back gracefully if invalid."""
    if isinstance(tz_name, str) and tz_name.strip():
        try:
            return ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Invalid timezone %r; falling back to %r", tz_name, fallback
            )
    else:
        logger.warning(
            "Empty or invalid timezone %r; falling back to %r", tz_name, fallback
        )
    return ZoneInfo(fallback)


def calc_reminder_time_and_day(
    original_day: int,
    time_str: str,
    lead_minutes: int,
    tz: ZoneInfo,
) -> tuple[int, time, str]:
    """Calculate shifted PTB weekday, timezone-aware time object, and 'HH:MM' string.

    For example, Monday (1) at '00:00' with lead_minutes=15 gives Sunday (0) at '23:45'.
    """
    if isinstance(original_day, bool) or not (0 <= original_day <= 6):
        raise ValueError(f"original_day must be between 0 and 6, got {original_day!r}")
    if isinstance(lead_minutes, bool) or not (0 <= lead_minutes <= 1440):
        raise ValueError(f"lead_minutes must be between 0 and 1440, got {lead_minutes!r}")

    normalized = normalize_time_str(time_str)
    hour, minute = map(int, normalized.split(":", 1))
    total_mins = hour * 60 + minute - lead_minutes

    day_shift, rem_total_mins = divmod(total_mins, 24 * 60)
    rem_day = (original_day + day_shift) % 7
    rem_hour, rem_min = divmod(rem_total_mins, 60)

    rem_time_obj = time(hour=rem_hour, minute=rem_min, tzinfo=tz)
    rem_str = f"{rem_hour:02d}:{rem_min:02d}"
    return rem_day, rem_time_obj, rem_str


async def send_message_safe(
    bot,
    storage: ScheduleStorage,
    chat_id: int,
    text: str,
    reply_markup=None,
    message_thread_id: int | None = None,
    parse_mode: str = "HTML",
    *,
    return_retryable: bool = False,
) -> tuple[bool, int] | tuple[bool, int, bool]:
    """Send a Telegram message with bounded retries for migration, missing topics, and rate limits.

    Returns (success, effective_chat_id), or (success, effective_chat_id, is_transient)
    when ``return_retryable=True``.
    """
    def _result(
        ok: bool,
        effective_chat_id: int,
        is_transient: bool = False,
    ) -> tuple[bool, int] | tuple[bool, int, bool]:
        if return_retryable:
            return ok, effective_chat_id, is_transient
        return ok, effective_chat_id

    current_chat_id = chat_id
    current_thread_id = message_thread_id
    migrated = False
    tried_threads: set[int] = set()
    retried_after_wait = False

    for _ in range(5):
        kwargs: dict = {
            "chat_id": current_chat_id,
            "text": text,
            "parse_mode": parse_mode,
        }
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        if current_thread_id is not None:
            kwargs["message_thread_id"] = current_thread_id

        try:
            await bot.send_message(**kwargs)
            return _result(True, current_chat_id, False)
        except ChatMigrated as exc:
            new_chat_id = getattr(exc, "new_chat_id", None)
            if new_chat_id is None:
                new_chat_id = getattr(exc, "migrate_to_chat_id", None)
            if new_chat_id is None:
                logger.error(
                    "ChatMigrated missing destination chat id for chat %s: %s",
                    current_chat_id,
                    exc,
                )
                return _result(False, current_chat_id, False)
            if migrated or new_chat_id == current_chat_id:
                logger.error(
                    "Repeated or self-referencing migration from chat %s to %s",
                    current_chat_id,
                    new_chat_id,
                )
                return _result(False, current_chat_id, False)
            logger.warning(
                "Chat %s migrated to %s; migrating stored data and retrying",
                current_chat_id,
                new_chat_id,
            )
            storage.migrate_chat_id(current_chat_id, new_chat_id)
            current_chat_id = new_chat_id
            migrated = True
        except Forbidden as exc:
            logger.warning(
                "Forbidden to message chat %s; deactivating chat: %s",
                current_chat_id,
                exc,
            )
            storage.deactivate_chat(current_chat_id)
            return _result(False, current_chat_id, False)
        except BadRequest as exc:
            # Must be caught before NetworkError (BadRequest inherits from NetworkError in PTB).
            err_lower = str(exc).lower()
            if (
                current_thread_id is not None
                and current_thread_id not in tried_threads
                and ("thread" in err_lower or "topic" in err_lower)
            ):
                tried_threads.add(current_thread_id)
                if hasattr(storage, "remove_subgroup_topics_for_thread"):
                    storage.remove_subgroup_topics_for_thread(
                        current_chat_id, current_thread_id
                    )
                settings = storage.get_chat_settings(current_chat_id)
                if (
                    settings.thread_id is not None
                    and settings.thread_id != current_thread_id
                    and settings.thread_id not in tried_threads
                ):
                    logger.warning(
                        "Topic/thread %s unavailable in chat %s; falling back to main topic %s: %s",
                        current_thread_id,
                        current_chat_id,
                        settings.thread_id,
                        exc,
                    )
                    current_thread_id = settings.thread_id
                    continue
                logger.warning(
                    "Topic/thread %s unavailable in chat %s; clearing if matched and retrying: %s",
                    current_thread_id,
                    current_chat_id,
                    exc,
                )
                if settings.thread_id == current_thread_id:
                    storage.update_chat_settings(current_chat_id, thread_id=None)
                current_thread_id = None
                continue
            logger.error(
                "BadRequest while sending message to chat %s: %s",
                current_chat_id,
                exc,
            )
            return _result(False, current_chat_id, False)
        except RetryAfter as exc:
            if retried_after_wait:
                logger.error(
                    "Repeated RetryAfter while sending message to chat %s: %s",
                    current_chat_id,
                    exc,
                )
                return _result(False, current_chat_id, True)
            raw_delay = exc.retry_after
            delay = (
                raw_delay.total_seconds()
                if isinstance(raw_delay, timedelta)
                else float(raw_delay)
            )
            bounded_delay = max(0.0, min(delay, 30.0))
            logger.warning(
                "Rate limited for chat %s; sleeping %.2fs and retrying once",
                current_chat_id,
                bounded_delay,
            )
            await asyncio.sleep(bounded_delay)
            retried_after_wait = True
        except TimedOut as exc:
            logger.warning(
                "Timed out while sending message to chat %s: %s",
                current_chat_id,
                exc,
            )
            return _result(False, current_chat_id, True)
        except NetworkError as exc:
            is_transient = not isinstance(exc, BadRequest)
            log_fn = logger.warning if is_transient else logger.error
            log_fn(
                "NetworkError while sending message to chat %s: %s",
                current_chat_id,
                exc,
            )
            return _result(False, current_chat_id, is_transient)
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            logger.warning(
                "Transient transport error while sending message to chat %s: %s",
                current_chat_id,
                exc,
            )
            return _result(False, current_chat_id, True)
        except TelegramError as exc:
            logger.error(
                "TelegramError while sending message to chat %s: %s",
                current_chat_id,
                exc,
            )
            return _result(False, current_chat_id, False)

    return _result(False, current_chat_id, False)
