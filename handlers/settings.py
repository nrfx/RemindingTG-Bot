"""Chat settings dashboard and /settings command handler."""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from models import ChatSettings
from scheduler_service import is_chat_paused
from storage import ScheduleStorage

from .common import (
    _escape_html,
    _extract_args_text,
    _format_lead_minutes,
    _format_mode_badge,
    _format_subgroup_badge,
    _get_storage,
    _today_local,
)
from .permissions import require_admin

PRESET_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("Asia/Irkutsk", "Иркутск (UTC+8)"),
    ("Europe/Moscow", "Москва (UTC+3)"),
    ("Asia/Krasnoyarsk", "Красноярск (UTC+7)"),
    ("Asia/Novosibirsk", "Новосибирск (UTC+7)"),
    ("Asia/Yekaterinburg", "Екатеринбург (UTC+5)"),
    ("Asia/Vladivostok", "Владивосток (UTC+10)"),
    ("Europe/Samara", "Самара (UTC+4)"),
    ("Europe/Kaliningrad", "Калининград (UTC+2)"),
)

PRESET_LEADS: tuple[tuple[str, str], ...] = (
    ("15", "за 15 мин"),
    ("15,0", "15 и 0 мин"),
    ("30,5", "30 и 5 мин"),
    ("10", "за 10 мин"),
    ("5", "за 5 мин"),
    ("0", "в начале"),
)


def _parse_lead_minutes_csv(raw: str) -> list[int]:
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not (1 <= len(tokens) <= 3):
        raise ValueError("Укажите от 1 до 3 значений через запятую (например: 15,0).")
    values: list[int] = []
    for tok in tokens:
        try:
            val = int(tok)
        except ValueError as exc:
            raise ValueError(f"«{tok}» не является целым числом.") from exc
        if not (0 <= val <= 1440):
            raise ValueError("Каждое значение должно быть от 0 до 1440 минут.")
        if val not in values:
            values.append(val)
    values.sort(reverse=True)
    return values


def _build_settings_view(
    storage: ScheduleStorage,
    chat: ChatSettings,
) -> tuple[str, InlineKeyboardMarkup]:
    paused, pause_label = is_chat_paused(storage, chat, _today_local(chat))
    group_line = _escape_html(chat.group_name) if chat.group_name else "не привязана (/setgroup)"
    thread_line = f"привязан (ID {chat.thread_id})" if chat.thread_id is not None else "общий чат"
    pause_line = f"активна ({pause_label})" if paused else "выкл"

    text = (
        "⚙️ <b>Настройки чата</b>\n\n"
        f"👥 <b>Группа:</b> {group_line}\n"
        f"👥 <b>Подгруппа:</b> {_format_subgroup_badge(chat.subgroup_filter)}\n"
        f"🔔 <b>Режим:</b> {_format_mode_badge(chat.notify_mode)}\n"
        f"⏰ <b>Напоминания:</b> {_format_lead_minutes(chat.reminder_minutes)}\n"
        f"🕐 <b>Часовой пояс:</b> <code>{_escape_html(chat.timezone)}</code>\n"
        f"📌 <b>Топик:</b> {thread_line}\n"
        f"⏸ <b>Пауза:</b> {pause_line}"
    )

    mode_btn = InlineKeyboardButton(
        f"Режим: {_format_mode_badge(chat.notify_mode)}",
        callback_data="set:mode",
    )

    current_csv = ",".join(str(m) for m in chat.reminder_minutes)
    lead_rows: list[list[InlineKeyboardButton]] = []
    for row_start in range(0, len(PRESET_LEADS), 3):
        row: list[InlineKeyboardButton] = []
        for csv_val, label in PRESET_LEADS[row_start : row_start + 3]:
            prefix = "✅ " if csv_val == current_csv else ""
            row.append(
                InlineKeyboardButton(
                    f"{prefix}{label}",
                    callback_data=f"set:lead:{csv_val}",
                )
            )
        lead_rows.append(row)

    topic_row = [InlineKeyboardButton("📌 Привязать топик", callback_data="set:thread")]
    if chat.thread_id is not None:
        topic_row.append(InlineKeyboardButton("✖ Сбросить топик", callback_data="set:thread_clr"))

    keyboard = [
        [mode_btn],
        *lead_rows,
        [
            InlineKeyboardButton("🕐 Часовой пояс", callback_data="set:tzmenu"),
            InlineKeyboardButton("🎯 Исключения", callback_data="set:ovr"),
        ],
        [
            InlineKeyboardButton("👥 Подгруппы", callback_data="set:sub"),
            InlineKeyboardButton("⏸ Пауза", callback_data="set:pause"),
        ],
        topic_row,
    ]
    return text, InlineKeyboardMarkup(keyboard)


def _build_tz_menu(current_tz: str) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    for start in range(0, len(PRESET_TIMEZONES), 2):
        row: list[InlineKeyboardButton] = []
        for idx in range(start, min(start + 2, len(PRESET_TIMEZONES))):
            tz_name, tz_label = PRESET_TIMEZONES[idx]
            prefix = "✅ " if tz_name == current_tz else ""
            row.append(
                InlineKeyboardButton(f"{prefix}{tz_label}", callback_data=f"set:tz:{idx}")
            )
        rows.append(row)
    rows.append([InlineKeyboardButton("← Назад", callback_data="set:back")])
    text = (
        "🕐 <b>Выберите часовой пояс</b>\n\n"
        f"Текущий: <code>{_escape_html(current_tz)}</code>\n"
        "Любой другой пояс IANA можно задать командой:\n"
        "<code>/settings tz Europe/Berlin</code>"
    )
    return text, InlineKeyboardMarkup(rows)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        text, markup = _build_settings_view(storage, chat)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    tokens = raw.split()
    sub = tokens[0].lower()

    if sub == "mode":
        if len(tokens) < 2 or tokens[1].lower() not in ("online", "all"):
            await update.effective_message.reply_text(
                "Использование: <code>/settings mode online</code> или <code>/settings mode all</code>",
                parse_mode="HTML",
            )
            return
        new_mode = tokens[1].lower()
        chat = storage.update_chat_settings(chat_id, notify_mode=new_mode)
        await update.effective_message.reply_text(
            f"✅ Режим уведомлений: <b>{_format_mode_badge(chat.notify_mode)}</b>",
            parse_mode="HTML",
        )
        return

    if sub == "tz":
        if len(tokens) < 2:
            await update.effective_message.reply_text(
                "Использование: <code>/settings tz Asia/Irkutsk</code>",
                parse_mode="HTML",
            )
            return
        tz_name = tokens[1].strip()
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
            await update.effective_message.reply_text(
                f"❌ Неизвестный часовой пояс: <code>{_escape_html(tz_name)}</code>",
                parse_mode="HTML",
            )
            return
        chat = storage.update_chat_settings(chat_id, timezone=tz_name)
        await update.effective_message.reply_text(
            f"✅ Часовой пояс обновлён: <code>{_escape_html(chat.timezone)}</code>",
            parse_mode="HTML",
        )
        return

    if sub == "lead":
        if len(tokens) < 2:
            await update.effective_message.reply_text(
                "Использование: <code>/settings lead 15,0</code>",
                parse_mode="HTML",
            )
            return
        try:
            leads = _parse_lead_minutes_csv("".join(tokens[1:]))
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {_escape_html(str(exc))}", parse_mode="HTML")
            return
        chat = storage.update_chat_settings(chat_id, reminder_minutes=leads)
        await update.effective_message.reply_text(
            f"✅ Напоминания: <b>{_format_lead_minutes(chat.reminder_minutes)}</b>",
            parse_mode="HTML",
        )
        return

    if sub == "thread":
        thread_id = getattr(update.effective_message, "message_thread_id", None)
        if thread_id is None:
            await update.effective_message.reply_text(
                "ℹ️ Выполните <code>/settings thread</code> внутри нужного топика форума.",
                parse_mode="HTML",
            )
            return
        storage.update_chat_settings(chat_id, thread_id=thread_id)
        await update.effective_message.reply_text(
            f"📌 Напоминания привязаны к этому топику (ID {thread_id})."
        )
        return

    if sub == "clearthread":
        storage.update_chat_settings(chat_id, thread_id=None)
        await update.effective_message.reply_text("✖ Привязка к топику сброшена.")
        return

    await update.effective_message.reply_text(
        "Доступные подкоманды:\n"
        "• <code>/settings mode online|all</code>\n"
        "• <code>/settings tz Asia/Irkutsk</code>\n"
        "• <code>/settings lead 15,0</code>\n"
        "• <code>/settings thread</code>\n"
        "• <code>/settings clearthread</code>",
        parse_mode="HTML",
    )
