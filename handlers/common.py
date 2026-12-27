"""Shared helpers, constants, formatting, and Telegram UI utilities for handlers."""

from __future__ import annotations

import html
from datetime import date, timedelta
from urllib.parse import urlparse

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from academic_calendar import resolve_timezone
from istu_parser import IstuScheduleParser
from models import ChatSettings
from scheduler_service import LessonView
from storage import ScheduleStorage

_TELEGRAM_CHUNK_LIMIT = 4000
_LOOKAHEAD_DAYS = 14
_MAX_CALLBACK_BYTES = 64

BOT_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Начало работы и справка"),
    BotCommand("help", "Список всех команд"),
    BotCommand("today", "Пары на сегодня"),
    BotCommand("next", "Ближайшая пара"),
    BotCommand("schedule", "Расписание на текущую неделю"),
    BotCommand("setgroup", "Привязать группу ИРНИТУ"),
    BotCommand("sync", "Обновить расписание сейчас"),
    BotCommand("ungroup", "Отвязать группу"),
    BotCommand("add", "Добавить пару вручную"),
    BotCommand("import", "Импортировать список пар"),
    BotCommand("remove", "Удалить ручную пару"),
    BotCommand("link", "Добавить ссылку к предмету"),
    BotCommand("links", "Список ссылок на предметы"),
    BotCommand("unlink", "Удалить ссылку предмета"),
    BotCommand("override", "Исключения уведомлений по предметам"),
    BotCommand("skip", "Пропустить пару один раз"),
    BotCommand("pause", "Поставить напоминания на паузу"),
    BotCommand("resume", "Возобновить напоминания"),
    BotCommand("subgroup", "Выбор подгруппы и топиков"),
    BotCommand("settings", "Настройки бота"),
]


def _escape_html(value: str) -> str:
    return html.escape(value or "", quote=True)


def _is_valid_http_url(value: str) -> bool:
    if not value:
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _get_storage(context: ContextTypes.DEFAULT_TYPE) -> ScheduleStorage:
    return context.application.bot_data["storage"]


def _get_parser(context: ContextTypes.DEFAULT_TYPE) -> IstuScheduleParser:
    return context.application.bot_data["parser"]


def _today_local(chat: ChatSettings) -> date:
    import handlers as _handlers_pkg

    return _handlers_pkg.datetime.now(resolve_timezone(chat.timezone)).date()


def _format_mode_badge(mode: str) -> str:
    return "🌐 Только онлайн" if mode == "online" else "📚 Все пары"


def _format_subgroup_badge(value: str) -> str:
    if not value or value == "all":
        return "все подгруппы"
    return f"подгруппа {value}"


def _format_lead_minutes(leads: list[int]) -> str:
    if not leads:
        return "не заданы"
    parts = ["в начале" if m == 0 else f"за {m} мин" for m in leads]
    return ", ".join(parts)


def _format_countdown(delta: timedelta) -> str:
    total_minutes = max(0, int(delta.total_seconds() // 60))
    if total_minutes == 0:
        return "меньше минуты"
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч")
    if minutes and days == 0:
        parts.append(f"{minutes} мин")
    return "через " + " ".join(parts)


def _truncate(text: str, limit: int = 48) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _split_text_chunks(text: str, limit: int = _TELEGRAM_CHUNK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if current_lines and current_len + line_len > limit:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0
        if len(line) > limit:
            # Extremely long single line: split safely into pieces.
            for start in range(0, len(line), limit):
                chunks.append(line[start : start + limit])
            continue
        current_lines.append(line)
        current_len += line_len
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks or [text]


async def _send_chunks(
    message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    chunks = _split_text_chunks(text)
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == len(chunks) - 1 else None
        await message.reply_text(
            chunk,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )


async def _safe_edit_message(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


def _fit_cb(data: str, context: ContextTypes.DEFAULT_TYPE, prefix: str, value: str) -> str:
    """Return callback data directly if <= 64 UTF-8 bytes, else store indirect key."""
    if len(data.encode("utf-8")) <= _MAX_CALLBACK_BYTES:
        return data
    cb_map: dict[str, str] = context.application.bot_data.setdefault("cb_map", {})
    key = str(len(cb_map))
    if value not in cb_map.values():
        cb_map[key] = value
    else:
        for existing_k, existing_v in cb_map.items():
            if existing_v == value:
                key = existing_k
                break
    return f"{prefix}~{key}"


def _resolve_cb_val(context: ContextTypes.DEFAULT_TYPE, raw: str) -> str:
    if raw.startswith("~"):
        cb_map: dict[str, str] = context.application.bot_data.get("cb_map", {})
        return cb_map.get(raw[1:], raw)
    return raw


def _extract_args_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    if context.args:
        return " ".join(context.args).strip()
    msg_text = (update.effective_message.text or "").strip()
    parts = msg_text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _format_location_badge(lv: LessonView) -> str:
    if lv.room:
        prefix = "🌐" if lv.is_online else "🚪"
        return f"{prefix} {_escape_html(lv.room)}"
    if lv.is_online:
        return "🌐 Онлайн"
    return "🏫 Очно"


def _format_lesson_entry(lv: LessonView, index: int | None = None) -> str:
    prefix = f"{index}. " if index is not None else "• "
    bell = "⏭" if lv.is_skipped else ("🔔" if lv.should_remind else "🔕")
    src_tag = " <i>[ручн.]</i>" if lv.source == "manual" else ""
    type_tag = f" ({_escape_html(lv.lesson_type)})" if lv.lesson_type else ""
    head = (
        f"{prefix}<b>{_escape_html(lv.time)}</b> {bell} "
        f"<b>{_escape_html(lv.subject)}</b>{type_tag}{src_tag}"
    )
    meta: list[str] = [_format_location_badge(lv)]
    if lv.subgroup:
        meta.append(f"👥 {_escape_html(lv.subgroup)}")
    if lv.teacher:
        meta.append(f"👤 {_escape_html(lv.teacher)}")
    if lv.is_skipped:
        meta.append("<i>пропущено</i>")
    return head + "\n   " + " · ".join(meta)


def _unique_url_buttons(lessons: list[LessonView]) -> InlineKeyboardMarkup | None:
    seen: set[str] = set()
    rows: list[list[InlineKeyboardButton]] = []
    for lv in lessons:
        url = lv.effective_url.strip()
        if not _is_valid_http_url(url) or url in seen:
            continue
        seen.add(url)
        label = f"🔗 {_truncate(lv.subject, 36)}"
        rows.append([InlineKeyboardButton(label, url=url)])
    return InlineKeyboardMarkup(rows) if rows else None
