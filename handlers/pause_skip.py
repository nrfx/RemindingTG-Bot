"""Pause, resume, and single-occurrence skip handlers (/skip, /pause, /resume)."""

from __future__ import annotations

import re
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from models import ChatSettings
from scheduler_service import get_lessons_for_chat_date, is_chat_paused
from storage import ScheduleStorage

from .common import (
    _LOOKAHEAD_DAYS,
    _escape_html,
    _extract_args_text,
    _get_storage,
    _today_local,
    _truncate,
)
from .permissions import require_admin

_DURATION_RE = re.compile(r"^(\d+)\s*[дd]?$", re.IGNORECASE)


def _build_pause_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup]:
    paused, label = is_chat_paused(storage, chat, _today_local(chat))
    if paused:
        status = f"⏸ Напоминания <b>на паузе</b> ({label})."
    else:
        status = "▶️ Напоминания сейчас <b>активны</b>."

    text = (
        f"{status}\n\n"
        "Выберите действие или укажите дату:\n"
        "<code>/pause 15.01.2027</code> · <code>/pause 7д</code> · <code>/resume</code>"
    )
    rows = [
        [
            InlineKeyboardButton("⏸ Бессрочно", callback_data="p:indef"),
            InlineKeyboardButton("⏸ На 7 дней", callback_data="p:7"),
        ],
        [InlineKeyboardButton("⏸ На 14 дней", callback_data="p:14")],
    ]
    if paused:
        rows.append([InlineKeyboardButton("▶️ Возобновить", callback_data="p:off")])
    rows.append([InlineKeyboardButton("← К настройкам", callback_data="set:back")])
    return text, InlineKeyboardMarkup(rows)


def _compute_skip_candidates(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> list[tuple[str, str, str]]:
    today = _today_local(chat)
    candidates: list[tuple[str, str, str]] = []
    for offset in range(_LOOKAHEAD_DAYS + 1):
        target_date = today + timedelta(days=offset)
        lessons = [
            lv
            for lv in get_lessons_for_chat_date(storage, chat, target_date)
            if lv.should_remind and not lv.is_skipped
        ]
        if lessons:
            for lv in lessons:
                label = f"{lv.time} — {lv.subject}"
                candidates.append((lv.occurrence_key, target_date.isoformat(), label))
            break
    return candidates


def _build_skip_view(
    storage: ScheduleStorage,
    context: ContextTypes.DEFAULT_TYPE,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup | None]:
    today = _today_local(chat)
    candidates = _compute_skip_candidates(storage, chat)
    active_skips = storage.list_skips(chat.chat_id, from_date=today.isoformat())

    context.application.bot_data.setdefault("skip_candidates", {})[chat.chat_id] = candidates
    context.application.bot_data.setdefault("skip_active", {})[chat.chat_id] = active_skips

    rows: list[list[InlineKeyboardButton]] = []
    for idx, (_, date_iso, label) in enumerate(candidates[:20]):
        ddmm = date.fromisoformat(date_iso).strftime("%d.%m")
        btn_label = _truncate(f"⏭ {ddmm} {label}", 56)
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"skip:add:{idx}")])

    for idx, (_, date_iso, label) in enumerate(active_skips[:20]):
        ddmm = date.fromisoformat(date_iso).strftime("%d.%m")
        disp = label or "пара"
        btn_label = _truncate(f"↩️ Вернуть: {ddmm} {disp}", 56)
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"skip:del:{idx}")])

    lines = ["⏭ <b>Разовый пропуск пары</b>"]
    if candidates:
        cand_date = date.fromisoformat(candidates[0][1]).strftime("%d.%m.%Y")
        lines.append(f"\nНажмите, чтобы пропустить пару ({cand_date}):")
    else:
        lines.append("\nНет ближайших напоминаний для пропуска.")
    if active_skips:
        lines.append(f"Активных пропусков: <b>{len(active_skips)}</b> (можно вернуть ниже).")
    return "\n".join(lines), InlineKeyboardMarkup(rows) if rows else None


async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    arg = _extract_args_text(update, context)
    if not arg:
        text, markup = _build_skip_view(storage, context, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    today = _today_local(chat)
    lessons = get_lessons_for_chat_date(storage, chat, today)
    if not lessons:
        await update.effective_message.reply_text("Сегодня пар нет — пропускать нечего.")
        return

    try:
        num = int(arg)
    except ValueError:
        await update.effective_message.reply_text(
            "Укажите номер пары из /today (например: <code>/skip 1</code>) или вызовите /skip без аргументов.",
            parse_mode="HTML",
        )
        return

    if not (1 <= num <= len(lessons)):
        await update.effective_message.reply_text(
            f"❌ Неверный номер. Сегодня пар: {len(lessons)}."
        )
        return

    lv = lessons[num - 1]
    label = f"{lv.time} — {lv.subject}"
    storage.add_skip(chat_id, lv.occurrence_key, today.isoformat(), label)
    await update.effective_message.reply_text(
        f"⏭ Пропущена пара на {today.strftime('%d.%m.%Y')}: "
        f"<b>{_escape_html(label)}</b>\nВернуть можно через /skip.",
        parse_mode="HTML",
    )


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    import handlers as _handlers_pkg

    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)
    chat = storage.get_chat_settings(chat_id)

    arg = _extract_args_text(update, context).strip()
    if not arg:
        text, markup = _build_pause_view(storage, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    low = arg.lower()
    if low in ("off", "снять", "нет", "resume"):
        storage.update_chat_settings(chat_id, paused_until=None)
        await update.effective_message.reply_text("▶️ Напоминания возобновлены.")
        return

    today = _today_local(chat)
    until: date | None = None

    dur_match = _DURATION_RE.match(arg)
    if dur_match:
        days = int(dur_match.group(1))
        if not (1 <= days <= 365):
            await update.effective_message.reply_text("❌ Укажите число дней от 1 до 365.")
            return
        until = today + timedelta(days=days)
    else:
        try:
            if "." in arg:
                until = _handlers_pkg.datetime.strptime(arg, "%d.%m.%Y").date()
            else:
                until = date.fromisoformat(arg)
        except ValueError:
            await update.effective_message.reply_text(
                "❌ Неверный формат. Используйте:\n"
                "<code>/pause 15.01.2027</code>, <code>/pause 7д</code> или <code>/pause off</code>",
                parse_mode="HTML",
            )
            return

    if until < today:
        await update.effective_message.reply_text("❌ Дата паузы не может быть в прошлом.")
        return

    storage.update_chat_settings(chat_id, paused_until=until.isoformat())
    await update.effective_message.reply_text(
        f"⏸ Напоминания на паузе до <b>{until.strftime('%d.%m.%Y')}</b> включительно.",
        parse_mode="HTML",
    )


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    if not await require_admin(update, context):
        return
    storage = _get_storage(context)
    chat_id = update.effective_chat.id
    storage.reactivate_chat(chat_id)

    storage.update_chat_settings(chat_id, paused_until=None)
    await update.effective_message.reply_text("▶️ Напоминания возобновлены.")
