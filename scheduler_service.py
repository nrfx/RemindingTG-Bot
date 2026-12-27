"""Scheduling, lesson merging, reminder formatting, and background jobs for RemindingTG-Bot."""

from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import urlparse

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import ContextTypes

from academic_calendar import (
    is_even_academic_week,
    ptb_weekday,
    resolve_timezone,
    send_message_safe,
    week_monday_for,
)
from istu_parser import IstuScheduleParser, ParserError
from models import ChatSettings, is_online_location
from storage import ScheduleStorage

logger = logging.getLogger(__name__)

_DEFAULT_SYNC_TZ = "Asia/Irkutsk"
_WEEK_SYNC_PAUSE_SECONDS = 0.4
_GROUP_SYNC_PAUSE_SECONDS = 1.5
_REMINDER_EARLY_TOLERANCE = timedelta(seconds=-15)
_REMINDER_LATE_TOLERANCE = timedelta(seconds=120)
_CLEANUP_RETENTION_DAYS = 14


@dataclass(slots=True)
class LessonView:
    """Unified view of a synced or manual lesson occurrence for a specific date."""

    occurrence_key: str
    source: str  # "synced" | "manual"
    lesson_id: str
    lesson_date: str  # ISO YYYY-MM-DD
    day_of_week: int
    time: str  # HH:MM
    parity: str
    subject: str
    lesson_type: str
    teacher: str
    subgroup: str
    room: str
    is_online: bool
    effective_url: str
    should_remind: bool
    is_skipped: bool
    thread_id: int | None


def _is_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _should_remind(
    storage: ScheduleStorage,
    chat: ChatSettings,
    source: str,
    subject: str,
    is_online: bool,
) -> bool:
    override = storage.get_subject_override(chat.chat_id, subject)
    if override == "ignore":
        return False
    if source == "manual" or override == "always" or chat.notify_mode == "all":
        return True
    return is_online


def get_lessons_for_chat_date(
    storage: ScheduleStorage,
    chat: ChatSettings,
    target_date: date,
) -> list[LessonView]:
    """Return merged, sorted synced and manual lessons for a chat on target_date."""
    date_iso = target_date.isoformat()
    weekday = ptb_weekday(target_date)
    expected_parity = "even" if is_even_academic_week(target_date) else "odd"

    views: list[LessonView] = []

    if chat.group_id:
        monday_iso = week_monday_for(target_date).isoformat()
        synced, count, _ = storage.is_week_synced(chat.group_id, monday_iso)
        if synced and count == 0:
            synced_lessons = []
        elif synced and count > 0:
            synced_lessons = storage.get_synced_lessons_for_date(chat.group_id, date_iso)
        else:
            # Site outage or not yet synced for this week: fall back to latest template.
            synced_lessons = [
                sl
                for sl in storage.get_latest_synced_template_lessons(chat.group_id)
                if sl.day_of_week == weekday and sl.parity in ("all", expected_parity)
            ]

        for sl in synced_lessons:
            occurrence_key = f"s:{sl.card_id}"
            subject_link = storage.get_link_for_subject(chat.chat_id, sl.subject)
            effective_url = (subject_link or sl.built_in_url or "").strip()
            is_online = bool(sl.is_online)
            views.append(
                LessonView(
                    occurrence_key=occurrence_key,
                    source="synced",
                    lesson_id=sl.card_id,
                    lesson_date=date_iso,
                    day_of_week=sl.day_of_week,
                    time=sl.time,
                    parity=sl.parity,
                    subject=sl.subject,
                    lesson_type=sl.lesson_type,
                    teacher=sl.teacher,
                    subgroup=sl.subgroup,
                    room=sl.room,
                    is_online=is_online,
                    effective_url=effective_url,
                    should_remind=_should_remind(
                        storage, chat, "synced", sl.subject, is_online
                    ),
                    is_skipped=storage.is_skipped(chat.chat_id, occurrence_key, date_iso),
                    thread_id=chat.thread_id,
                )
            )

    for ml in storage.list_manual_lessons(chat.chat_id):
        if ml.day != weekday or ml.parity not in ("all", expected_parity):
            continue
        occurrence_key = f"m:{ml.id}"
        subject_link = storage.get_link_for_subject(chat.chat_id, ml.name)
        effective_url = (ml.url or subject_link or "").strip()
        is_online = is_online_location("", ml.name, ml.url)
        thread_id = ml.thread_id if ml.thread_id is not None else chat.thread_id
        views.append(
            LessonView(
                occurrence_key=occurrence_key,
                source="manual",
                lesson_id=ml.id,
                lesson_date=date_iso,
                day_of_week=ml.day,
                time=ml.time,
                parity=ml.parity,
                subject=ml.name,
                lesson_type="",
                teacher="",
                subgroup="",
                room="",
                is_online=is_online,
                effective_url=effective_url,
                should_remind=_should_remind(
                    storage, chat, "manual", ml.name, is_online
                ),
                is_skipped=storage.is_skipped(chat.chat_id, occurrence_key, date_iso),
                thread_id=thread_id,
            )
        )

    views.sort(
        key=lambda lv: (
            lv.time,
            0 if lv.source == "synced" else 1,
            lv.subject,
            lv.subgroup,
        )
    )
    return views


def is_chat_paused(
    storage: ScheduleStorage,
    chat: ChatSettings,
    today_local: date,
) -> tuple[bool, str | None]:
    """Return (is_paused, human_label), auto-clearing expired or invalid pause dates."""
    raw = chat.paused_until
    if not raw:
        return False, None

    if raw == "indefinite":
        return True, "бессрочно"

    try:
        until = date.fromisoformat(raw)
    except ValueError:
        logger.warning("Clearing invalid paused_until=%r for chat %s", raw, chat.chat_id)
        storage.update_chat_settings(chat.chat_id, paused_until=None)
        return False, None

    if today_local <= until:
        return True, until.strftime("%d.%m.%Y")

    storage.update_chat_settings(chat.chat_id, paused_until=None)
    return False, None


def format_reminder_message(
    lesson: LessonView,
    lead_minutes: int,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Format an HTML reminder message and optional connection button."""
    if lead_minutes == 0:
        header = "🔔 <b>Пара начинается прямо сейчас!</b>"
    else:
        header = (
            f"⏰ <b>Напоминание!</b>\n\n"
            f"Через <b>{lead_minutes} мин</b> начнётся занятие:"
        )

    subject_line = f"📘 <b>{html.escape(lesson.subject)}</b>"
    if lesson.lesson_type:
        subject_line += f" ({html.escape(lesson.lesson_type)})"

    lines = [header, "", subject_line]
    if lesson.subgroup:
        lines.append(f"👥 {html.escape(lesson.subgroup)}")
    if lesson.teacher:
        lines.append(f"👤 {html.escape(lesson.teacher)}")
    if lesson.room:
        prefix = "🌐" if lesson.is_online else "🚪"
        lines.append(f"{prefix} {html.escape(lesson.room)}")
    elif lesson.is_online:
        lines.append("🌐 Онлайн")
    lines.append(f"🕒 Начало: <b>{html.escape(lesson.time)}</b>")

    markup: InlineKeyboardMarkup | None = None
    if _is_http_url(lesson.effective_url):
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔗 Подключиться к паре", url=lesson.effective_url.strip())]]
        )

    return "\n".join(lines), markup


async def sync_group_schedule(
    parser: IstuScheduleParser,
    storage: ScheduleStorage,
    group_id: str,
    ref_date: date,
) -> tuple[int, int]:
    """Fetch and persist current and next academic weeks for a group."""
    monday_cur = week_monday_for(ref_date)
    monday_next = monday_cur + timedelta(days=7)

    ws_cur = await parser.parse_week_schedule(group_id, monday_cur)
    storage.save_synced_week(ws_cur)

    await asyncio.sleep(_WEEK_SYNC_PAUSE_SECONDS)

    ws_next = await parser.parse_week_schedule(group_id, monday_next)
    storage.save_synced_week(ws_next)

    return len(ws_cur.lessons), len(ws_next.lessons)


async def sync_all_linked_groups_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic job syncing all linked ISTU groups and pruning old records."""
    storage: ScheduleStorage = context.application.bot_data["storage"]
    parser: IstuScheduleParser = context.application.bot_data["parser"]
    ref_date = datetime.now(resolve_timezone(_DEFAULT_SYNC_TZ)).date()

    seen_groups: set[str] = set()
    groups = storage.get_linked_groups()
    first = True

    for group_id, group_name in groups:
        if group_id in seen_groups:
            continue
        seen_groups.add(group_id)

        if not first:
            await asyncio.sleep(_GROUP_SYNC_PAUSE_SECONDS)
        first = False

        try:
            cur_count, next_count = await sync_group_schedule(
                parser, storage, group_id, ref_date
            )
            logger.info(
                "Synced group %s (%s): current=%d, next=%d",
                group_id,
                group_name,
                cur_count,
                next_count,
            )
        except ParserError as exc:
            logger.warning(
                "Failed to sync group %s (%s): %s", group_id, group_name, exc
            )
        except Exception:
            logger.exception("Unexpected error syncing group %s (%s)", group_id, group_name)

    try:
        storage.cleanup_old_records(
            (ref_date - timedelta(days=_CLEANUP_RETENTION_DAYS)).isoformat()
        )
    except Exception:
        logger.exception("Failed to clean up old schedule records")


async def dispatch_due_reminders_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic job dispatching due lesson reminders with deduplication."""
    storage: ScheduleStorage = context.application.bot_data["storage"]

    for chat in storage.get_all_active_chats():
        try:
            tz = resolve_timezone(chat.timezone)
            now_local = datetime.now(tz)
            today = now_local.date()

            if is_chat_paused(storage, chat, today)[0]:
                continue

            current_chat_id = chat.chat_id
            tomorrow = today + timedelta(days=1)

            for target_date in (today, tomorrow):
                date_iso = target_date.isoformat()
                lessons = get_lessons_for_chat_date(storage, chat, target_date)

                for lesson in lessons:
                    if not lesson.should_remind or lesson.is_skipped:
                        continue

                    try:
                        lesson_time = time.fromisoformat(lesson.time)
                    except ValueError:
                        logger.warning(
                            "Skipping lesson %s with invalid time %r in chat %s",
                            lesson.occurrence_key,
                            lesson.time,
                            current_chat_id,
                        )
                        continue

                    lesson_dt = datetime.combine(target_date, lesson_time, tzinfo=tz)
                    for lead_min in chat.reminder_minutes:
                        remind_dt = lesson_dt - timedelta(minutes=lead_min)
                        delta = now_local - remind_dt
                        if not (_REMINDER_EARLY_TOLERANCE <= delta <= _REMINDER_LATE_TOLERANCE):
                            continue

                        if not storage.mark_reminder_sent(
                            current_chat_id, lesson.occurrence_key, date_iso, lead_min
                        ):
                            continue

                        text, markup = format_reminder_message(lesson, lead_min)
                        try:
                            res = await send_message_safe(
                                context.bot,
                                storage,
                                current_chat_id,
                                text,
                                reply_markup=markup,
                                message_thread_id=lesson.thread_id,
                                return_retryable=True,
                            )
                        except (TimedOut, RetryAfter, httpx.HTTPError, TimeoutError, OSError) as exc:
                            logger.warning(
                                "Transient exception sending reminder for chat %s lesson %s lead %s: %s",
                                current_chat_id,
                                lesson.occurrence_key,
                                lead_min,
                                exc,
                            )
                            ok, new_chat_id, is_transient = False, current_chat_id, True
                        except NetworkError as exc:
                            # BadRequest inherits from NetworkError in PTB; treat BadRequest as permanent.
                            is_transient = not isinstance(exc, BadRequest)
                            logger.warning(
                                "%s error sending reminder for chat %s lesson %s lead %s: %s",
                                "Transient network" if is_transient else "Permanent BadRequest",
                                current_chat_id,
                                lesson.occurrence_key,
                                lead_min,
                                exc,
                            )
                            ok, new_chat_id = False, current_chat_id
                        else:
                            if isinstance(res, tuple) and len(res) == 3:
                                ok, new_chat_id, is_transient = res
                            else:
                                ok, new_chat_id = res
                                is_transient = False

                        if new_chat_id != current_chat_id:
                            current_chat_id = new_chat_id
                        if not ok:
                            if is_transient:
                                storage.unmark_reminder_sent(
                                    current_chat_id,
                                    lesson.occurrence_key,
                                    date_iso,
                                    lead_min,
                                )
                                logger.warning(
                                    "Transient reminder delivery failure for chat %s lesson %s lead %s; unmarked for retry",
                                    current_chat_id,
                                    lesson.occurrence_key,
                                    lead_min,
                                )
                            else:
                                logger.warning(
                                    "Reminder delivery failed for chat %s lesson %s lead %s",
                                    current_chat_id,
                                    lesson.occurrence_key,
                                    lead_min,
                                )
        except Exception:
            logger.exception("Error dispatching reminders for chat %s", chat.chat_id)
