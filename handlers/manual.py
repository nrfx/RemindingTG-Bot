"""Manual lesson handlers (/add, /import, /remove) and parsing helpers."""

from __future__ import annotations

import re
from datetime import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from models import DAYS_RU, DAYS_SHORT_BY_NUM, ManualLesson, normalize_time_str
from storage import ScheduleStorage

from .common import (
    _escape_html,
    _extract_args_text,
    _get_storage,
    _is_valid_http_url,
    _send_chunks,
    _truncate,
)
from .permissions import require_admin

_MAX_INVALID_IMPORT_LINES = 10

_PARITY_ALIASES: dict[str, str] = {
    "ЧЕТ": "even",
    "ЧЁТ": "even",
    "ЧЕТНАЯ": "even",
    "ЧЁТНАЯ": "even",
    "ЧЕТН": "even",
    "ЧЁТН": "even",
    "EVEN": "even",
    "НЕЧЕТ": "odd",
    "НЕЧЁТ": "odd",
    "НЕЧЕТНАЯ": "odd",
    "НЕЧЁТНАЯ": "odd",
    "НЕЧЕТН": "odd",
    "НЕЧЁТН": "odd",
    "ODD": "odd",
    "ВСЕ": "all",
    "КАЖДАЯ": "all",
    "КАЖДУЮ": "all",
    "ALL": "all",
}

_PARITY_LABELS: dict[str, str] = {
    "even": "чётная",
    "odd": "нечётная",
    "all": "все",
}

_FIRST_CMD_RE = re.compile(r"^/import(?:@\w+)?(?:\s+|$)", re.IGNORECASE)


def _parse_manual_lesson_line(raw_line: str, thread_id: int | None) -> dict:
    """Parse 'ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]' into storage dict."""
    parts = raw_line.strip().split()
    if len(parts) < 3:
        raise ValueError("ожидается: ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [ссылка]")

    day_key = parts[0].upper()
    if day_key not in DAYS_RU:
        raise ValueError(f"неизвестный день «{parts[0]}» (нужно ПН..ВС)")
    day = DAYS_RU[day_key]

    try:
        time_str = normalize_time_str(parts[1])
    except ValueError as exc:
        raise ValueError(f"некорректное время «{parts[1]}»") from exc

    idx = 2
    parity = "all"
    if idx < len(parts) and parts[idx].upper() in _PARITY_ALIASES:
        parity = _PARITY_ALIASES[parts[idx].upper()]
        idx += 1

    rest = parts[idx:]
    if not rest:
        raise ValueError("не указано название пары")

    url = ""
    if rest[-1].lower().startswith(("http://", "https://")):
        candidate = rest.pop()
        if not _is_valid_http_url(candidate):
            raise ValueError("некорректная ссылка")
        url = candidate

    if not rest:
        raise ValueError("не указано название пары")

    name = " ".join(rest).strip()
    return {
        "day": day,
        "time": time_str,
        "parity": parity,
        "name": name,
        "url": url,
        "thread_id": thread_id,
    }


def _midnight_shift_warnings(time_str: str, leads: list[int]) -> list[str]:
    t = time.fromisoformat(time_str)
    lesson_mins = t.hour * 60 + t.minute
    warnings: list[str] = []
    for lead in leads:
        if lead > lesson_mins:
            rem_mins = (lesson_mins - lead) % 1440
            rh, rm = divmod(rem_mins, 60)
            warnings.append(
                f"напоминание за {lead} мин придёт накануне в {rh:02d}:{rm:02d}"
            )
    return warnings


def _get_manual_remove_view(
    storage: ScheduleStorage,
    chat_id: int,
) -> tuple[str, InlineKeyboardMarkup | None]:
    lessons = storage.list_manual_lessons(chat_id)
    if not lessons:
        return "📭 Ручных пар нет.", None
    rows: list[list[InlineKeyboardButton]] = []
    for i, ml in enumerate(lessons, start=1):
        day_short = DAYS_SHORT_BY_NUM.get(ml.day, "?")
        label = _truncate(f"🗑 {i}. {day_short} {ml.time} — {ml.name}", 58)
        rows.append([InlineKeyboardButton(label, callback_data=f"del:{ml.id}")])
    text = (
        "🗑 <b>Удаление ручной пары</b>\n\n"
        "Нажмите на пару, которую хотите удалить:"
    )
    return text, InlineKeyboardMarkup(rows)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    raw = _extract_args_text(update, context)
    if not raw:
        await update.effective_message.reply_text(
            "Использование:\n"
            "<code>/add ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]</code>\n\n"
            "Пример:\n"
            "<code>/add ПН 08:15 ЧЕТ Высшая математика https://telemost.yandex.ru/...</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    thread_id = getattr(update.effective_message, "message_thread_id", None)
    try:
        parsed = _parse_manual_lesson_line(raw, thread_id)
    except ValueError as exc:
        await update.effective_message.reply_text(
            f"❌ Ошибка: {_escape_html(str(exc))}\n\n"
            "Формат: <code>/add ДЕНЬ ЧЧ:ММ [ЧЕТ/НЕЧЕТ/ВСЕ] Название [https://...]</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    ml = storage.add_manual_lesson(
        chat_id=chat_id,
        day=parsed["day"],
        time_str=parsed["time"],
        parity=parsed["parity"],
        name=parsed["name"],
        url=parsed["url"],
        thread_id=parsed["thread_id"],
    )
    day_short = DAYS_SHORT_BY_NUM.get(ml.day, "?")
    parity_label = _PARITY_LABELS.get(ml.parity, ml.parity)
    lines = [
        "✅ <b>Пара добавлена!</b>\n",
        f"• <b>{day_short} {_escape_html(ml.time)}</b> ({parity_label}) — "
        f"{_escape_html(ml.name)}",
    ]
    if ml.url:
        lines.append(f"• Ссылка: {_escape_html(ml.url)}")
    if ml.thread_id is not None:
        lines.append(f"• Топик: ID {ml.thread_id}")
    warnings = _midnight_shift_warnings(ml.time, chat.reminder_minutes)
    for w in warnings:
        lines.append(f"⚠️ {_escape_html(w)}")

    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def cmd_import(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    text = update.effective_message.text or ""
    raw_lines = text.splitlines()
    candidate_lines: list[tuple[int, str]] = []
    for idx, line in enumerate(raw_lines, start=1):
        stripped = line.strip()
        if idx == 1 and _FIRST_CMD_RE.match(stripped):
            remainder = _FIRST_CMD_RE.sub("", stripped, count=1).strip()
            if remainder:
                candidate_lines.append((idx, remainder))
            continue
        if stripped:
            candidate_lines.append((idx, stripped))

    if not candidate_lines:
        await update.effective_message.reply_text(
            "Отправьте список пар со следующей строки после <code>/import</code>:\n\n"
            "<code>/import\n"
            "ПН 08:15 ЧЕТ Матан https://telemost.yandex.ru/...\n"
            "СР 10:00 Физика</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    thread_id = getattr(update.effective_message, "message_thread_id", None)
    valid_items: list[dict] = []
    errors: list[str] = []

    for line_no, raw_line in candidate_lines:
        try:
            valid_items.append(_parse_manual_lesson_line(raw_line, thread_id))
        except ValueError as exc:
            errors.append(
                f"Строка {line_no}: <code>{_escape_html(_truncate(raw_line, 40))}</code> — "
                f"{_escape_html(str(exc))}"
            )

    added: list[ManualLesson] = []
    if valid_items:
        added = storage.bulk_add_manual_lessons(chat_id, valid_items)

    lines = [f"📥 Импортировано пар: <b>{len(added)}</b>"]
    if errors:
        lines.append(f"\n⚠️ Пропущено строк с ошибками: <b>{len(errors)}</b>")
        lines.extend(errors[:_MAX_INVALID_IMPORT_LINES])
        if len(errors) > _MAX_INVALID_IMPORT_LINES:
            lines.append(f"…и ещё {len(errors) - _MAX_INVALID_IMPORT_LINES}")

    await _send_chunks(update.effective_message, "\n".join(lines))


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    arg = _extract_args_text(update, context)
    if not arg:
        text, markup = _get_manual_remove_view(storage, chat_id)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return

    lessons = storage.list_manual_lessons(chat_id)
    if not lessons:
        await update.effective_message.reply_text("📭 Ручных пар нет.")
        return

    try:
        num = int(arg)
    except ValueError:
        await update.effective_message.reply_text(
            "Укажите номер пары из списка (например: <code>/remove 1</code>) или вызовите /remove без аргументов.",
            parse_mode="HTML",
        )
        return

    if not (1 <= num <= len(lessons)):
        await update.effective_message.reply_text(
            f"❌ Неверный номер. Доступно: от 1 до {len(lessons)}."
        )
        return

    target = lessons[num - 1]
    removed = storage.remove_manual_lesson_by_id(chat_id, target.id)
    if not removed:
        await update.effective_message.reply_text("❌ Не удалось найти эту пару.")
        return

    day_short = DAYS_SHORT_BY_NUM.get(removed.day, "?")
    await update.effective_message.reply_text(
        f"🗑 Удалена пара: <b>{day_short} {_escape_html(removed.time)} — {_escape_html(removed.name)}</b>",
        parse_mode="HTML",
    )
